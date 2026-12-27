"""Unit tests for b7pro_dseconds.py (B7PRO_DSECONDS 5s Blitz engine)."""
from __future__ import annotations

import unittest

from b7pro_dseconds import (
    B7PRODSecondsManager,
    _PairDSecondsState,
    _SMASeededEMA,
    _WilderRSI,
)


class TestB7PRODSeconds(unittest.TestCase):
    def test_sma_seeded_ema_math(self) -> None:
        ema = _SMASeededEMA(3)
        self.assertIsNone(ema.update(10.0))
        self.assertIsNone(ema.update(20.0))
        self.assertAlmostEqual(ema.update(30.0), 20.0, places=9)  # SMA(10, 20, 30)
        self.assertAlmostEqual(ema.update(40.0), 30.0, places=9)  # (40-20)*0.5 + 20
        self.assertAlmostEqual(ema.prev_value, 20.0, places=9)

    def test_wilder_rsi_sma_seed(self) -> None:
        rsi = _WilderRSI(3)
        self.assertIsNone(rsi.update(None, 10.0))
        self.assertIsNone(rsi.update(10.0, 12.0))  # +2
        self.assertIsNone(rsi.update(12.0, 11.0))  # -1
        val = rsi.update(11.0, 14.0)               # +3 -> avg_g=5/3, avg_l=1/3 -> RS=5
        self.assertAlmostEqual(val, 100.0 - (100.0 / 6.0), places=9)

    def test_invalid_params_raise(self) -> None:
        with self.assertRaises(ValueError):
            _PairDSecondsState("TEST", ema_fast_period=10, ema_slow_period=5)
        with self.assertRaises(ValueError):
            _PairDSecondsState("TEST", rsi_buy_max=30.0, rsi_sell_min=40.0)
        with self.assertRaises(ValueError):
            _PairDSecondsState("TEST", cooldown_sec=-1.0)

    def test_nan_inf_and_negative_price_rejected(self) -> None:
        st = _PairDSecondsState("Z-CRY/IDX")
        for bad in (float("nan"), float("inf"), float("-inf"), 0.0, -5.0):
            sig, diag = st.on_tick(bad, epoch_ts=1000.0)
            self.assertIsNone(sig)
            self.assertEqual(diag["reason"], "INVALID_PRICE")
        sig, diag = st.on_tick(100.0, epoch_ts=float("nan"))
        self.assertIsNone(sig)
        self.assertEqual(diag["reason"], "INVALID_PRICE")

    def test_late_tick_and_flush_guard(self) -> None:
        st = _PairDSecondsState("Z-CRY/IDX")
        st.on_tick(100.0, epoch_ts=1000.2)
        st.on_tick(100.5, epoch_ts=1002.0)
        # Late tick before flush must be dropped
        st.on_tick(99.0, epoch_ts=998.0)
        self.assertEqual(st._current_bar.tick_count, 2)
        self.assertEqual(st._current_bar.up_ticks, 1)

        # Flush closes bucket 1000
        st.flush_if_expired(now_ts=1005.1)
        self.assertEqual(st._bar_count, 1)
        self.assertIsNone(st._current_bar)

        # Late tick belonging to flushed bucket must be ignored
        st.on_tick(102.0, epoch_ts=1004.9)
        self.assertEqual(st._bar_count, 1)
        self.assertIsNone(st._current_bar)

    def test_seed_candles_and_signal_generation(self) -> None:
        mgr = B7PRODSecondsManager(cooldown_sec=10.0, min_ticks_per_bar=2, min_atr_ratio=5e-6)
        bars = [
            {
                "bucket_start": i * 5,
                "open": 640.0 + i * 0.02,
                "high": 640.0 + i * 0.02 + 0.04,
                "low": 640.0 + i * 0.02 - 0.01,
                "close": 640.0 + i * 0.02 + 0.03,
                "ticks": 5,
            }
            for i in range(1, 21)
        ]
        n = mgr.seed_candles("Z-CRY/IDX", bars, now_ts=110.0)
        self.assertEqual(n, 20)
        self.assertTrue(mgr.is_seeded("Z-CRY/IDX"))

        # Feed reversal & recovery ticks to trigger at least one valid signal
        price = 640.6
        signals = []
        base_ts = 110.0
        for i in range(250):
            drift = -0.025 if (i % 100) < 50 else 0.03
            price += drift
            sig, _ = mgr.tick("Z-CRY/IDX", price, epoch_ts=base_ts + i * 0.5)
            if sig is not None:
                signals.append(sig)

        self.assertGreater(len(signals), 0)
        first = signals[0]
        self.assertIn(first.direction, ("BUY", "SELL"))
        self.assertIn(first.duration_seconds, (5, 15, 30))
        self.assertGreaterEqual(first.confidence, 65)
        self.assertLessEqual(first.confidence, 100)
        self.assertGreater(first.tick_count, 0)

    def test_stale_gap_skipped(self) -> None:
        mgr = B7PRODSecondsManager(cooldown_sec=0.0, max_close_delay_sec=3.5)
        price = 640.0
        base_ts = 1000.0
        # Warm up 16 bars cleanly
        for i in range(160):
            price += 0.015 if (i % 80) < 40 else -0.012
            mgr.tick("Z-CRY/IDX", price, epoch_ts=base_ts + i * 0.5)

        # Jump 20 seconds -> must not emit stale signal
        flushed = mgr.flush_all(now_ts=base_ts + 100.0, emit_signal=True)
        self.assertEqual(flushed, [])

    def test_htf_filter_and_reset(self) -> None:
        mgr = B7PRODSecondsManager(
            ema_htf_period=20,
            require_htf_trend=True,
            cooldown_sec=10.0,
            min_confidence=60,
        )
        # Strong uptrend followed by pullback & resume -> BUY aligned with HTF
        price = 100.0
        ts = 1000.0
        sigs = []
        for i in range(400):
            if i < 200:
                price += 0.05
            elif i < 245:
                price -= 0.03
            else:
                price += 0.06
            s, _ = mgr.tick("PAIR", price, epoch_ts=ts + i * 0.5)
            if s:
                sigs.append(s)
        for s in sigs:
            self.assertIsNotNone(s.ema_htf)
            if s.direction == "BUY":
                self.assertGreater(s.ema_fast, s.ema_slow)
        mgr.reset()

    def test_z_cry_idx_micro_scale_generates_signal(self) -> None:
        # Realistic Z-CRY/IDX scale observed in signals_live.csv (~641.867240, step 1e-6)
        mgr = B7PRODSecondsManager(
            cooldown_sec=15.0,
            min_ticks_per_bar=2,
            min_atr_ratio=1e-9,
            rsi_buy_max=74.0,
            rsi_sell_min=26.0,
        )
        price = 641.867240
        ts = 2000.0
        sigs = []
        for i in range(400):
            price += 1e-6 if (i % 100) < 55 else -1e-6
            s, _ = mgr.tick("Z-CRY/IDX", price, epoch_ts=ts + i * 0.5)
            if s is not None:
                sigs.append(s)
        self.assertGreater(len(sigs), 0)
        self.assertTrue(all(s.atr > 0 for s in sigs))
        self.assertTrue(all(s.direction in ("BUY", "SELL") for s in sigs))


if __name__ == "__main__":
    unittest.main()

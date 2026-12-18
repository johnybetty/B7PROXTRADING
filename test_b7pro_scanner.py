import threading
import time
import unittest

from b7pro_scanner import B7PROScanner, B7PROScannerManager


def _make_candles(n: int, start_m: int = 1000, base_price: float = 100.0, step: float = 0.2, spread: float = 1.0):
    candles = []
    price = base_price
    for i in range(n):
        o = round(price, 4)
        c = round(price + step, 4)
        hi = round(max(o, c) + spread * 0.2, 4)
        lo = round(min(o, c) - spread * 0.2, 4)
        candles.append({
            "o": o,
            "h": hi,
            "l": lo,
            "c": c,
            "m": start_m + i,
        })
        price = c
    return candles


class TestB7PROScanner(unittest.TestCase):
    def test_warmup_and_flat_guard(self):
        short = _make_candles(29)
        res = B7PROScanner.scan(short)
        self.assertEqual(res["signal"], "WAIT")
        self.assertEqual(res["market"], "Need 30 candles")

        flat = [{"o": 100.0, "h": 100.0, "l": 100.0, "c": 100.0, "m": 1000 + i} for i in range(30)]
        res_flat = B7PROScanner.scan(flat)
        self.assertEqual(res_flat["signal"], "WAIT")
        self.assertEqual(res_flat["market"], "Flat")

    def test_sideways_mid_range_damps_single_pa(self):
        # Oscillating flat-trend candles -> abs(trend) <= 0.25 and near ~ 0
        candles = []
        for i in range(29):
            if i % 2 == 0:
                candles.append({"o": 100.0, "h": 102.0, "l": 98.0, "c": 101.0, "m": 1000 + i})
            else:
                candles.append({"o": 101.0, "h": 102.0, "l": 98.0, "c": 100.0, "m": 1000 + i})
        # Add a Bullish Marubozu right in the middle of the 98..102 range
        candles.append({"o": 99.6, "h": 100.8, "l": 99.6, "c": 100.8, "m": 1029})

        res = B7PROScanner.scan(candles)
        self.assertEqual(res["market"], "Sideways")
        self.assertNotIn(res["signal"], ("BUY", "SELL"))
        self.assertLess(res["score"], 55)

    def test_overextended_spike_damped(self):
        # 29 normal uptrend candles + 1 giant exhaustion candle (> 3.5 * avg)
        candles = _make_candles(29, step=0.25, spread=0.5)
        last_c = candles[-1]["c"]
        candles.append({
            "o": last_c,
            "h": last_c + 4.5,
            "l": last_c - 0.1,
            "c": last_c + 4.3,
            "m": 1029,
        })
        res = B7PROScanner.scan(candles)
        self.assertEqual(res["market"], "Overextended")
        self.assertLess(res["score"], 55)
        self.assertNotEqual(res["signal"], "BUY")

    def test_pa_opposing_strong_context_does_not_force_reversal(self):
        # Strong uptrend, last candle pokes slightly above prior high and closes just below it
        # creating Bearish False Breakout against strong bullish context
        candles = _make_candles(29, step=0.6, spread=0.8)
        prior_hi = max(c["h"] for c in candles[-12:-1])
        last_c = candles[-1]["c"]
        candles.append({
            "o": last_c,
            "h": prior_hi + 0.8,
            "l": last_c - 0.05,
            "c": prior_hi - 0.05,
            "m": 1029,
        })
        res = B7PROScanner.scan(candles)
        self.assertNotEqual(res["signal"], "SELL")

    def test_entry_timing_gate_and_seed_candles(self):
        mgr = B7PROScannerManager(cooldown_seconds=45.0, min_score=55, entry_min_sec=55.0)
        base_ts = 1760000000  # divisible by 60? let's align cleanly
        base_ts = (base_ts // 60) * 60

        seed_rows = []
        price = 100.0
        for i in range(35):
            ts = base_ts + i * 60
            o = round(price, 4)
            c = round(price + 0.5, 4)
            seed_rows.append({
                "created_at": ts,
                "open": o,
                "high": round(c + 0.1, 4),
                "low": round(o - 0.1, 4),
                "close": c,
            })
            price = c

        # Also test ISO timestamp parsing on one row
        cur_candle_id = base_ts + 35 * 60
        cnt = mgr.seed_candles("Z-CRY/IDX", seed_rows, now_ts=float(cur_candle_id + 5))
        self.assertEqual(cnt, 35)
        self.assertTrue(mgr.is_seeded("Z-CRY/IDX"))

        # Feed ticks across all 5 segments; early segments must NOT emit B7PROSignal
        for seg_sec, p in [(5.0, price + 0.1), (18.0, price + 0.2), (30.0, price + 0.3), (42.0, price + 0.5)]:
            sig, diag = mgr.tick("Z-CRY/IDX", p, seg_sec, cur_candle_id, epoch_ts=float(cur_candle_id) + seg_sec)
            self.assertIsNone(sig)
            if diag["signal"] in ("BUY", "SELL"):
                self.assertIn("Tunggu close M1", diag["reason"])

        # Final segment >= 55s with strong breakout close emits BUY signal
        sig_final, diag_final = mgr.tick(
            "Z-CRY/IDX",
            price + 0.75,
            56.0,
            cur_candle_id,
            epoch_ts=float(cur_candle_id) + 56.0,
        )
        self.assertIsNotNone(sig_final)
        self.assertEqual(sig_final.direction, "BUY")
        self.assertEqual(sig_final.duration_seconds, 60)
        self.assertGreaterEqual(sig_final.confidence, 55)
        self.assertTrue(diag_final["micro"])

        # Duplicate tick on same candle must not re-fire
        sig_dup, _ = mgr.tick(
            "Z-CRY/IDX",
            price + 0.8,
            58.0,
            cur_candle_id,
            epoch_ts=float(cur_candle_id) + 58.0,
        )
        self.assertIsNone(sig_dup)

    def test_out_of_order_tick_and_seed_preserves_live_candle(self):
        mgr = B7PROScannerManager()
        c_id = 1760004000
        mgr.tick("EUR/USD", 1.1000, 10.0, c_id, epoch_ts=float(c_id + 10))
        mgr.tick("EUR/USD", 1.1050, 20.0, c_id, epoch_ts=float(c_id + 20))

        # Out-of-order older candle tick must be ignored
        mgr.warmup_tick("EUR/USD", 0.9999, 55.0, c_id - 60)
        st = mgr._get("EUR/USD")
        self.assertEqual(st.current_candle_id, c_id)
        self.assertEqual(len(st.current_ticks), 2)
        self.assertEqual(st.candles[-1]["c"], 1.1050)

        # Seeding must not overwrite active live candle
        mgr.seed_candles("EUR/USD", [
            {"created_at": "2025-10-09T09:05:00Z", "open": 1.09, "high": 1.095, "low": 1.089, "close": 1.094},
            {"created_at": c_id, "open": 1.00, "high": 1.00, "low": 1.00, "close": 1.00},
        ], now_ts=float(c_id + 25))
        self.assertEqual(st.candles[-1]["c"], 1.1050)

    def test_historical_matching_and_performance(self):
        # Create 240 candles with a repeating 4-candle bullish motif so matches >= 15
        candles = []
        price = 100.0
        for i in range(240):
            phase = i % 4
            if phase in (0, 1):
                o, c = price, price + 0.3
                h, l = c + 0.05, o - 0.05
            elif phase == 2:
                o, c = price, price - 0.15
                h, l = o + 0.05, c - 0.05
            else:
                o, c = price, price + 0.45
                h, l = c + 0.05, o - 0.05
            candles.append({"o": round(o, 4), "h": round(h, 4), "l": round(l, 4), "c": round(c, 4), "m": 2000 + i})
            price = c

        t0 = time.perf_counter()
        res = B7PROScanner.scan(candles)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(res["history"])
        self.assertGreaterEqual(res["matches"], 15)
        self.assertLess(elapsed_ms, 100.0)

    def test_thread_safety_concurrent_access(self):
        mgr = B7PROScannerManager()
        seed = _make_candles(60, start_m=29000000)
        seed_dicts = [{"m": c["m"], "o": c["o"], "h": c["h"], "l": c["l"], "c": c["c"]} for c in seed]
        mgr.seed_candles("Z-CRY/IDX", seed_dicts, now_ts=float(29000060 * 60))

        errors = []
        base_cid = 29000060 * 60

        def worker(tid: int):
            try:
                for step in range(40):
                    cid = base_cid + (step // 5) * 60
                    sec = float((step % 5) * 12 + 2)
                    price = 112.0 + step * 0.05 + tid * 0.01
                    if tid % 2 == 0:
                        mgr.tick("Z-CRY/IDX", price, sec, cid, epoch_ts=float(cid) + sec)
                    else:
                        mgr.warmup_tick("Z-CRY/IDX", price, sec, cid)
                    if step == 20 and tid == 0:
                        mgr.reset("Z-CRY/IDX")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])


if __name__ == "__main__":
    unittest.main()

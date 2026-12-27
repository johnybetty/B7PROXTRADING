"""B7PRO_DSECONDS - 5-Second Tick-Aggregated Blitz Signal Engine (5s / 15s / 30s).

Production-hardened engine for BPRO7X_app (zero external deps, Chaquopy-ready):
  - Aggregates live ticks into closed 5-second OHLC bars (100% anti-repainting)
  - Full `math.isfinite()` validation, late-tick guard (incl. post-flush), & stale-gap guard
  - Standard SMA-seeded EMA(5/13/36), Wilder RSI(7), and Wilder ATR(10) in O(1)
  - Micro order-flow tick delta ratio ((up_ticks - down_ticks) / total_moves)
  - Minimum ticks-per-bar, scale-normalized ATR%, ATR baseline, & weak-cross guards
  - Optional HTF EMA(36) (~3m) trend filter + dynamic confluence scoring (0..100)
  - `flush_if_expired()` / `flush_all()` for timely bar close during quiet feeds
  - Adaptive Blitz expiry output: duration_seconds in (5, 15, 30)

Catatan:
  Indikator bukan jaminan profit. Selalu lakukan backtest, forward test (demo),
  dan uji coba mandiri sebelum digunakan pada akun riil.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import threading
import time
from typing import Any, Deque, Dict, List, Optional, Tuple


@dataclass(frozen=True)
class B7PRODSecondsSignal:
    pair: str
    candle_id: int
    bucket_start: int
    direction: str                  # "BUY" | "SELL"
    duration_seconds: int           # 5 | 15 | 30
    timeframe_label: str            # "5s" | "15s" | "30s"
    confidence: int                 # 0..100
    pattern: str                    # e.g. "B7PRO_DSECONDS_15S_MOMENTUM_15S"
    reason: str
    rsi: float
    atr: float
    ema_fast: float
    ema_slow: float
    ema_htf: Optional[float] = None
    tick_delta: float = 0.0
    body_ratio: float = 0.0
    tick_count: int = 0


@dataclass
class Bar5s:
    bucket_start: int
    open: float
    high: float
    low: float
    close: float
    tick_count: int = 1
    up_ticks: int = 0
    down_ticks: int = 0

    @property
    def tick_delta_ratio(self) -> float:
        moves = self.up_ticks + self.down_ticks
        if moves == 0:
            return 0.0
        return (self.up_ticks - self.down_ticks) / float(moves)


class _SMASeededEMA:
    """EMA O(1) yang di-seed dengan SMA `period` nilai pertama."""

    __slots__ = ("period", "alpha", "_seed_buf", "value", "prev_value")

    def __init__(self, period: int) -> None:
        self.period = int(period)
        self.alpha = 2.0 / (self.period + 1.0)
        self._seed_buf: List[float] = []
        self.value: Optional[float] = None
        self.prev_value: Optional[float] = None

    def reset(self) -> None:
        self._seed_buf.clear()
        self.value = None
        self.prev_value = None

    def update(self, price: float) -> Optional[float]:
        self.prev_value = self.value
        if self.value is None:
            self._seed_buf.append(price)
            if len(self._seed_buf) < self.period:
                return None
            self.value = sum(self._seed_buf) / float(self.period)
            self._seed_buf.clear()
            return self.value
        self.value = (price - self.value) * self.alpha + self.value
        return self.value


class _WilderRSI:
    """Wilder's RSI O(1) dengan seed SMA dari `period` perubahan harga pertama."""

    __slots__ = ("period", "_gains", "_losses", "_avg_gain", "_avg_loss", "value")

    def __init__(self, period: int) -> None:
        self.period = int(period)
        self._gains: List[float] = []
        self._losses: List[float] = []
        self._avg_gain: Optional[float] = None
        self._avg_loss: Optional[float] = None
        self.value: Optional[float] = None

    def reset(self) -> None:
        self._gains.clear()
        self._losses.clear()
        self._avg_gain = None
        self._avg_loss = None
        self.value = None

    def update(self, prev_close: Optional[float], curr_close: float) -> Optional[float]:
        if prev_close is None:
            return None
        diff = curr_close - prev_close
        gain = max(0.0, diff)
        loss = max(0.0, -diff)

        p = self.period
        if self._avg_gain is None or self._avg_loss is None:
            self._gains.append(gain)
            self._losses.append(loss)
            if len(self._gains) < p:
                return None
            self._avg_gain = sum(self._gains) / float(p)
            self._avg_loss = sum(self._losses) / float(p)
            self._gains.clear()
            self._losses.clear()
        else:
            self._avg_gain = (self._avg_gain * (p - 1) + gain) / float(p)
            self._avg_loss = (self._avg_loss * (p - 1) + loss) / float(p)

        if self._avg_loss == 0.0:
            self.value = 100.0 if self._avg_gain > 0.0 else 50.0
        else:
            rs = self._avg_gain / self._avg_loss
            self.value = 100.0 - (100.0 / (1.0 + rs))
        return self.value


class _WilderATR:
    """Wilder's ATR O(1) dengan seed SMA dari `period` True Range pertama."""

    __slots__ = ("period", "_tr_buf", "value", "prev_value")

    def __init__(self, period: int) -> None:
        self.period = int(period)
        self._tr_buf: List[float] = []
        self.value: Optional[float] = None
        self.prev_value: Optional[float] = None

    def reset(self) -> None:
        self._tr_buf.clear()
        self.value = None
        self.prev_value = None

    def update(self, bar: Bar5s, prev_close: Optional[float]) -> Optional[float]:
        if prev_close is None:
            tr = bar.high - bar.low
        else:
            tr = max(
                bar.high - bar.low,
                abs(bar.high - prev_close),
                abs(bar.low - prev_close),
            )

        self.prev_value = self.value
        p = self.period
        if self.value is None:
            self._tr_buf.append(tr)
            if len(self._tr_buf) < p:
                return None
            self.value = sum(self._tr_buf) / float(p)
            self._tr_buf.clear()
            return self.value

        self.value = (self.value * (p - 1) + tr) / float(p)
        return self.value


class _PairDSecondsState:
    """Thread-safe per-pair 5s bar builder & B7PRO_DSECONDS evaluator."""

    TIMEFRAME_SEC = 5

    def __init__(
        self,
        pair: str,
        ema_fast_period: int = 5,
        ema_slow_period: int = 13,
        ema_htf_period: int = 36,
        rsi_period: int = 7,
        atr_period: int = 10,
        rsi_buy_max: float = 74.0,
        rsi_sell_min: float = 26.0,
        min_ticks_per_bar: int = 2,
        min_atr_ratio: float = 1e-9,
        min_atr_rel_baseline: float = 0.45,
        min_cross_sep_atr: float = 0.015,
        require_htf_trend: bool = False,
        min_confidence: int = 65,
        cooldown_sec: float = 15.0,
        max_close_delay_sec: float = 3.5,
        max_history: int = 300,
    ) -> None:
        if ema_fast_period < 2 or ema_slow_period <= ema_fast_period:
            raise ValueError("ema_fast_period harus >= 2 dan < ema_slow_period")
        if ema_htf_period <= ema_slow_period:
            raise ValueError("ema_htf_period harus > ema_slow_period")
        if rsi_period < 2 or atr_period < 2:
            raise ValueError("rsi_period dan atr_period harus >= 2")
        if not (0.0 < rsi_sell_min < rsi_buy_max < 100.0):
            raise ValueError("Rentang RSI tidak valid: 0 < rsi_sell_min < rsi_buy_max < 100")
        if cooldown_sec < 0.0 or max_close_delay_sec <= 0.0:
            raise ValueError("cooldown_sec harus >= 0 dan max_close_delay_sec harus > 0")

        self.pair = pair
        self.ema_fast_period = int(ema_fast_period)
        self.ema_slow_period = int(ema_slow_period)
        self.ema_htf_period = int(ema_htf_period)
        self.rsi_period = int(rsi_period)
        self.atr_period = int(atr_period)
        self.rsi_buy_max = float(rsi_buy_max)
        self.rsi_sell_min = float(rsi_sell_min)
        self.min_ticks_per_bar = max(1, int(min_ticks_per_bar))
        self.min_atr_ratio = float(min_atr_ratio)
        self.min_atr_rel_baseline = float(min_atr_rel_baseline)
        self.min_cross_sep_atr = float(min_cross_sep_atr)
        self.require_htf_trend = bool(require_htf_trend)
        self.min_confidence = int(min_confidence)
        self.cooldown_sec = float(cooldown_sec)
        self.max_close_delay_sec = float(max_close_delay_sec)

        self._bars: Deque[Bar5s] = deque(maxlen=max_history)
        self._current_bar: Optional[Bar5s] = None
        self._last_closed_bucket: Optional[int] = None
        self._prev_close: Optional[float] = None
        self._bar_count: int = 0

        self._ema_fast = _SMASeededEMA(self.ema_fast_period)
        self._ema_slow = _SMASeededEMA(self.ema_slow_period)
        self._ema_htf = _SMASeededEMA(self.ema_htf_period)
        self._rsi = _WilderRSI(self.rsi_period)
        self._atr = _WilderATR(self.atr_period)
        self._atr_history: Deque[float] = deque(maxlen=30)

        self._last_signal_ts: Optional[float] = None
        self._last_signal_bucket: Optional[int] = None
        self._last_diag: Optional[Dict[str, Any]] = None
        self.seeded: bool = False
        self._lock = threading.RLock()

    @property
    def min_bars_needed(self) -> int:
        # +1 agar EMA slow sudah memiliki prev_value dan value saat evaluasi cross pertama
        return max(self.ema_slow_period + 1, self.rsi_period + 1, self.atr_period)

    @property
    def last_diagnostics(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._last_diag) if self._last_diag is not None else {
                "signal": "WAIT",
                "reason": "WAITING_FIRST_TICK",
                "side": "NEUTRAL",
                "bars_5s": self._bar_count,
            }

    @classmethod
    def _bucket_of(cls, ts: float) -> int:
        return int(math.floor(ts / cls.TIMEFRAME_SEC) * cls.TIMEFRAME_SEC)

    def _reset_indicators(self) -> None:
        self._ema_fast.reset()
        self._ema_slow.reset()
        self._ema_htf.reset()
        self._rsi.reset()
        self._atr.reset()
        self._atr_history.clear()
        self._prev_close = None

    def _advance_indicators(self, closed_bar: Bar5s) -> Tuple[Optional[float], Optional[float], Optional[float]]:
        prev_close = self._prev_close
        self._ema_fast.update(closed_bar.close)
        self._ema_slow.update(closed_bar.close)
        ema_htf = self._ema_htf.update(closed_bar.close)
        rsi = self._rsi.update(prev_close, closed_bar.close)
        atr = self._atr.update(closed_bar, prev_close)
        if atr is not None:
            self._atr_history.append(atr)
        self._prev_close = closed_bar.close
        return rsi, atr, ema_htf

    def seed_candles(self, candle_dicts: List[dict], now_ts: Optional[float] = None) -> int:
        """Seed historical closed 5s bars when broker feed provides them."""
        if not candle_dicts:
            with self._lock:
                return len(self._bars)
        if now_ts is None:
            now_ts = time.time()
        if not math.isfinite(now_ts):
            with self._lock:
                return len(self._bars)
        now_bucket = self._bucket_of(now_ts)

        with self._lock:
            by_bucket: Dict[int, Bar5s] = {b.bucket_start: b for b in self._bars}
            for item in candle_dicts:
                try:
                    raw_ts = item.get("bucket_start") or item.get("created_at") or item.get("time") or item.get("timestamp") or 0
                    ts = float(raw_ts)
                    if ts > 1e12:
                        ts /= 1000.0
                    if not math.isfinite(ts) or ts <= 0.0:
                        continue
                    bucket = self._bucket_of(ts)
                    if bucket >= now_bucket:
                        continue
                    o = float(item.get("open") or item.get("close") or 0.0)
                    cl = float(item.get("close") or o)
                    h = float(item.get("high") or max(o, cl))
                    l = float(item.get("low") or min(o, cl))
                    if not all(math.isfinite(v) and v > 0.0 for v in (o, h, l, cl)):
                        continue
                    t_cnt = max(self.min_ticks_per_bar, int(item.get("ticks") or item.get("tick_count") or self.min_ticks_per_bar))
                    by_bucket[bucket] = Bar5s(bucket, o, max(o, h, cl), min(o, l, cl), cl, t_cnt)
                except (TypeError, ValueError):
                    continue

            if not by_bucket:
                return len(self._bars)

            self._bars.clear()
            self._reset_indicators()
            for bk in sorted(by_bucket.keys()):
                if bk < now_bucket:
                    bar = by_bucket[bk]
                    self._bars.append(bar)
                    self._advance_indicators(bar)
                    self._last_closed_bucket = bk

            self._bar_count = len(self._bars)
            self.seeded = True
            self._last_diag = None
            return self._bar_count

    def _close_and_evaluate(
        self,
        closed_bar: Bar5s,
        epoch_ts: float,
        candle_id: int,
        emit_signal: bool,
    ) -> Tuple[Optional[B7PRODSecondsSignal], Dict[str, Any]]:
        prev_close = self._prev_close
        prev_atr = self._atr.value  # Simpan sebelum update agar TR bar ini tidak terdilusi

        self._bars.append(closed_bar)
        self._bar_count += 1
        self._last_closed_bucket = closed_bar.bucket_start

        rsi, atr, ema_htf = self._advance_indicators(closed_bar)
        prev_fast = self._ema_fast.prev_value
        curr_fast = self._ema_fast.value
        prev_slow = self._ema_slow.prev_value
        curr_slow = self._ema_slow.value

        needed = self.min_bars_needed
        if (
            self._bar_count < needed
            or rsi is None
            or atr is None
            or prev_fast is None
            or curr_fast is None
            or prev_slow is None
            or curr_slow is None
        ):
            diag: Dict[str, Any] = {
                "signal": "WAIT",
                "reason": f"B7PRO_DSECONDS WARM-UP 5s ({self._bar_count}/{needed} bar)",
                "side": "NEUTRAL",
                "bars_5s": self._bar_count,
            }
            self._last_diag = diag
            return None, diag

        avg_atr = sum(self._atr_history) / float(len(self._atr_history)) if self._atr_history else atr
        atr_pct = atr / max(closed_bar.close, 1e-12)
        atr_rel = atr / max(avg_atr, 1e-12) if avg_atr > 0.0 else 1.0
        delta = closed_bar.tick_delta_ratio

        bias = "BUY" if curr_fast > curr_slow else ("SELL" if curr_fast < curr_slow else "NEUTRAL")
        base_diag: Dict[str, Any] = {
            "signal": "HOLD",
            "side": bias,
            "bars_5s": self._bar_count,
            "rsi": round(rsi, 2),
            "atr": atr,
            "atr_rel": round(atr_rel, 2),
            "ema_fast": curr_fast,
            "ema_slow": curr_slow,
            "ema_htf": ema_htf,
            "tick_count": closed_bar.tick_count,
            "tick_delta": round(delta, 2),
        }

        # Filter 1: Minimum ticks per 5s bar (cegah bar 1-tick / likuiditas kosong)
        if closed_bar.tick_count < self.min_ticks_per_bar:
            base_diag["reason"] = f"[5s] LOW_TICKS ({closed_bar.tick_count}/{self.min_ticks_per_bar}) | RSI:{rsi:.1f}"
            self._last_diag = base_diag
            return None, base_diag

        # Filter 2: Minimum ATR (cegah pasar datar/stagnan yang rawan whipsaw)
        has_enough_baseline = len(self._atr_history) >= 5
        if atr <= 0.0 or atr_pct < self.min_atr_ratio or (has_enough_baseline and atr_rel < self.min_atr_rel_baseline):
            base_diag["reason"] = f"[5s] LOW_ATR (Flat Market) | ATR%:{atr_pct*100:.4f}% | RSI:{rsi:.1f}"
            self._last_diag = base_diag
            return None, base_diag

        bull_cross = prev_fast <= prev_slow and curr_fast > curr_slow
        bear_cross = prev_fast >= prev_slow and curr_fast < curr_slow
        ema_sep = abs(curr_fast - curr_slow)

        # Filter 3: Minimal jarak cross EMA (hindari cross noise pecahan desimal mikro)
        if (bull_cross or bear_cross) and ema_sep < (atr * self.min_cross_sep_atr):
            sep_fmt = ".8f" if atr < 1e-4 else ".6f"
            base_diag["reason"] = f"[5s] WEAK_CROSS | Sep:{ema_sep:{sep_fmt}} < ATR*{self.min_cross_sep_atr} | RSI:{rsi:.1f}"
            self._last_diag = base_diag
            return None, base_diag

        direction: Optional[str] = None
        if bull_cross and rsi <= self.rsi_buy_max and closed_bar.close > closed_bar.open:
            direction = "BUY"
        elif bear_cross and rsi >= self.rsi_sell_min and closed_bar.close < closed_bar.open:
            direction = "SELL"

        if direction is None:
            cross_txt = "BULL_X" if bull_cross else ("BEAR_X" if bear_cross else ("EMA_UP" if curr_fast >= curr_slow else "EMA_DN"))
            base_diag["reason"] = (
                f"[5s] OBSERVING | {cross_txt} | RSI:{rsi:.1f} | ATR:{atr_rel:.2f}x | "
                f"d:{delta:+.2f} | Ticks:{closed_bar.tick_count}"
            )
            self._last_diag = base_diag
            return None, base_diag

        # Filter 4: Keselarasan tren HTF opsional (EMA36 ~3 menit)
        htf_aligned = False
        if ema_htf is not None:
            htf_aligned = (closed_bar.close > ema_htf) if direction == "BUY" else (closed_bar.close < ema_htf)
            if self.require_htf_trend and not htf_aligned:
                base_diag["reason"] = f"[5s] COUNTER_HTF | EMA{self.ema_htf_period} | RSI:{rsi:.1f}"
                self._last_diag = base_diag
                return None, base_diag

        # Hitung kualitas momentum & confluence score (0..100)
        bar_range = max(closed_bar.high - closed_bar.low, 1e-12)
        bar_tr = bar_range if prev_close is None else max(
            bar_range,
            abs(closed_bar.high - prev_close),
            abs(closed_bar.low - prev_close),
        )
        atr_ref = prev_atr if (prev_atr is not None and prev_atr > 0.0) else atr
        body_ratio = abs(closed_bar.close - closed_bar.open) / bar_range
        bar_tr_ratio = bar_tr / max(atr_ref, 1e-12)
        rsi_room = (self.rsi_buy_max - rsi) if direction == "BUY" else (rsi - self.rsi_sell_min)

        conf = 50
        if htf_aligned:
            conf += 15
        if body_ratio >= 0.65:
            conf += 15
        elif body_ratio >= 0.45:
            conf += 10
        if (direction == "BUY" and delta >= 0.20) or (direction == "SELL" and delta <= -0.20):
            conf += 10
        if bar_tr_ratio >= 0.85:
            conf += 10
        conf = min(100, conf)

        if conf < self.min_confidence:
            base_diag["confidence"] = conf
            base_diag["reason"] = f"[5s] LOW_CONF ({conf}<{self.min_confidence}) | Body:{int(body_ratio*100)}% | d:{delta:+.2f}"
            self._last_diag = base_diag
            return None, base_diag

        # Hitung durasi Blitz paling optimal: 5s / 15s / 30s
        if bar_tr_ratio >= 1.25 and body_ratio >= 0.60 and rsi_room >= 1.0:
            duration_sec = 5
            tier = "BURST_5S"
        elif bar_tr_ratio >= 0.85 and body_ratio >= 0.42:
            duration_sec = 15
            tier = "MOMENTUM_15S"
        else:
            duration_sec = 30
            tier = "FOLLOW_30S"

        bar_close_ts = closed_bar.bucket_start + self.TIMEFRAME_SEC
        fresh_close = (epoch_ts - float(bar_close_ts)) <= self.max_close_delay_sec
        tf_label = f"{duration_sec}s"
        htf_txt = " | HTF:OK" if htf_aligned else ""
        reason = (
            f"[{tf_label}] EMA{self.ema_fast_period}x{self.ema_slow_period} {direction} | "
            f"C:{conf}% | RSI:{rsi:.1f} | TR:{bar_tr_ratio:.2f}xATR | "
            f"Body:{int(body_ratio*100)}% | d:{delta:+.2f} | Ticks:{closed_bar.tick_count}{htf_txt}"
        )

        diag: Dict[str, Any] = dict(base_diag)
        diag.update({
            "signal": direction,
            "side": direction,
            "confidence": conf,
            "duration_seconds": duration_sec,
            "timeframe_label": tf_label,
            "reason": reason,
        })
        self._last_diag = diag

        if not emit_signal:
            return None, diag

        if not fresh_close:
            diag["reason"] = f"{reason} | STALE_GAP_SKIP"
            return None, diag

        if closed_bar.bucket_start == self._last_signal_bucket:
            return None, diag
        if self._last_signal_ts is not None and (float(bar_close_ts) - self._last_signal_ts) < self.cooldown_sec:
            diag["reason"] = f"{reason} | COOLDOWN"
            return None, diag

        self._last_signal_ts = float(bar_close_ts)
        self._last_signal_bucket = closed_bar.bucket_start
        sig = B7PRODSecondsSignal(
            pair=self.pair,
            candle_id=int(candle_id),
            bucket_start=closed_bar.bucket_start,
            direction=direction,
            duration_seconds=duration_sec,
            timeframe_label=tf_label,
            confidence=conf,
            pattern=f"B7PRO_DSECONDS_{tf_label.upper()}_{tier}",
            reason=reason,
            rsi=round(rsi, 2),
            atr=atr,
            ema_fast=curr_fast,
            ema_slow=curr_slow,
            ema_htf=ema_htf,
            tick_delta=round(delta, 3),
            body_ratio=round(body_ratio, 3),
            tick_count=closed_bar.tick_count,
        )
        return sig, diag

    def on_tick(
        self,
        price: float,
        epoch_ts: Optional[float] = None,
        candle_id: Optional[int] = None,
        emit_signal: bool = True,
    ) -> Tuple[Optional[B7PRODSecondsSignal], Dict[str, Any]]:
        if epoch_ts is None:
            epoch_ts = time.time()
        if not (math.isfinite(price) and math.isfinite(epoch_ts)) or price <= 0.0:
            return None, {"signal": "WAIT", "reason": "INVALID_PRICE", "side": "NEUTRAL"}
        if candle_id is None:
            candle_id = int(epoch_ts // 60) * 60

        bucket = self._bucket_of(epoch_ts)

        with self._lock:
            # Abaikan tick yang masuk ke bucket yang sudah ditutup / di-flush
            if self._last_closed_bucket is not None and bucket <= self._last_closed_bucket:
                return None, self.last_diagnostics

            if self._current_bar is None:
                self._current_bar = Bar5s(bucket, price, price, price, price, 1)
                needed = self.min_bars_needed
                if self._bar_count < needed:
                    diag = {
                        "signal": "WAIT",
                        "reason": f"B7PRO_DSECONDS WARM-UP 5s ({self._bar_count}/{needed} bar)",
                        "side": "NEUTRAL",
                        "bars_5s": self._bar_count,
                    }
                    self._last_diag = diag
                    return None, diag
                return None, self.last_diagnostics

            # Proteksi late tick (jangan mengotori bar yang sudah lewat / sedang berjalan)
            if bucket < self._current_bar.bucket_start:
                return None, self.last_diagnostics

            if bucket > self._current_bar.bucket_start:
                closed_bar = self._current_bar
                sig, diag = self._close_and_evaluate(
                    closed_bar=closed_bar,
                    epoch_ts=epoch_ts,
                    candle_id=candle_id,
                    emit_signal=emit_signal,
                )
                self._current_bar = Bar5s(bucket, price, price, price, price, 1)
                return sig, diag

            # Update bar 5 detik aktif + statistik tick delta intra-bar
            cur = self._current_bar
            if price > cur.close:
                cur.up_ticks += 1
            elif price < cur.close:
                cur.down_ticks += 1
            if price > cur.high:
                cur.high = price
            if price < cur.low:
                cur.low = price
            cur.close = price
            cur.tick_count += 1

            needed = self.min_bars_needed
            if self._bar_count < needed:
                diag = {
                    "signal": "WAIT",
                    "reason": f"B7PRO_DSECONDS WARM-UP 5s ({self._bar_count}/{needed} bar | Ticks:{cur.tick_count})",
                    "side": "NEUTRAL",
                    "bars_5s": self._bar_count,
                }
                self._last_diag = diag
                return None, diag

            if self._last_diag is not None:
                return None, dict(self._last_diag)

            return None, {"signal": "HOLD", "reason": "[5s] OBSERVING BAR AKTIF", "side": "NEUTRAL"}

    def flush_if_expired(
        self,
        now_ts: Optional[float] = None,
        candle_id: Optional[int] = None,
        emit_signal: bool = True,
    ) -> Tuple[Optional[B7PRODSecondsSignal], Dict[str, Any]]:
        """Tutup bar 5s aktif jika waktu sudah melewati akhir bucket walau tick sedang sepi."""
        ts = time.time() if now_ts is None else float(now_ts)
        if not math.isfinite(ts):
            return None, self.last_diagnostics
        if candle_id is None:
            candle_id = int(ts // 60) * 60

        with self._lock:
            if self._current_bar is None:
                return None, self.last_diagnostics
            if ts < float(self._current_bar.bucket_start + self.TIMEFRAME_SEC):
                return None, self.last_diagnostics

            closed_bar = self._current_bar
            self._current_bar = None
            return self._close_and_evaluate(
                closed_bar=closed_bar,
                epoch_ts=ts,
                candle_id=candle_id,
                emit_signal=emit_signal,
            )

    def reset_cooldown(self) -> None:
        with self._lock:
            self._last_signal_ts = None
            self._last_signal_bucket = None


class B7PRODSecondsManager:
    """Thread-friendly manager holding per-pair B7PRO_DSECONDS state."""

    def __init__(
        self,
        ema_fast_period: int = 5,
        ema_slow_period: int = 13,
        ema_htf_period: int = 36,
        rsi_period: int = 7,
        atr_period: int = 10,
        rsi_buy_max: float = 74.0,
        rsi_sell_min: float = 26.0,
        min_ticks_per_bar: int = 2,
        min_atr_ratio: float = 1e-9,
        min_atr_rel_baseline: float = 0.45,
        min_cross_sep_atr: float = 0.015,
        require_htf_trend: bool = False,
        min_confidence: int = 65,
        cooldown_sec: float = 15.0,
        max_close_delay_sec: float = 3.5,
    ) -> None:
        self.ema_fast_period = ema_fast_period
        self.ema_slow_period = ema_slow_period
        self.ema_htf_period = ema_htf_period
        self.rsi_period = rsi_period
        self.atr_period = atr_period
        self.rsi_buy_max = rsi_buy_max
        self.rsi_sell_min = rsi_sell_min
        self.min_ticks_per_bar = min_ticks_per_bar
        self.min_atr_ratio = min_atr_ratio
        self.min_atr_rel_baseline = min_atr_rel_baseline
        self.min_cross_sep_atr = min_cross_sep_atr
        self.require_htf_trend = require_htf_trend
        self.min_confidence = min_confidence
        self.cooldown_sec = cooldown_sec
        self.max_close_delay_sec = max_close_delay_sec
        self._pairs: Dict[str, _PairDSecondsState] = {}
        self._lock = threading.RLock()

    def _get(self, pair: str) -> _PairDSecondsState:
        with self._lock:
            st = self._pairs.get(pair)
            if st is None:
                st = _PairDSecondsState(
                    pair=pair,
                    ema_fast_period=self.ema_fast_period,
                    ema_slow_period=self.ema_slow_period,
                    ema_htf_period=self.ema_htf_period,
                    rsi_period=self.rsi_period,
                    atr_period=self.atr_period,
                    rsi_buy_max=self.rsi_buy_max,
                    rsi_sell_min=self.rsi_sell_min,
                    min_ticks_per_bar=self.min_ticks_per_bar,
                    min_atr_ratio=self.min_atr_ratio,
                    min_atr_rel_baseline=self.min_atr_rel_baseline,
                    min_cross_sep_atr=self.min_cross_sep_atr,
                    require_htf_trend=self.require_htf_trend,
                    min_confidence=self.min_confidence,
                    cooldown_sec=self.cooldown_sec,
                    max_close_delay_sec=self.max_close_delay_sec,
                )
                self._pairs[pair] = st
            return st

    def is_seeded(self, pair: str) -> bool:
        with self._lock:
            st = self._pairs.get(pair)
            return bool(st and st.seeded)

    def seed_candles(self, pair: str, candle_dicts: List[dict], now_ts: Optional[float] = None) -> int:
        return self._get(pair).seed_candles(candle_dicts, now_ts=now_ts)

    def warmup_tick(self, pair: str, price: float, epoch_ts: Optional[float] = None, candle_id: Optional[int] = None) -> None:
        self._get(pair).on_tick(price=price, epoch_ts=epoch_ts, candle_id=candle_id, emit_signal=False)

    def tick(
        self,
        pair: str,
        price: float,
        epoch_ts: Optional[float] = None,
        candle_id: Optional[int] = None,
    ) -> Tuple[Optional[B7PRODSecondsSignal], Dict[str, Any]]:
        return self._get(pair).on_tick(price=price, epoch_ts=epoch_ts, candle_id=candle_id, emit_signal=True)

    def flush_all(
        self,
        now_ts: Optional[float] = None,
        emit_signal: bool = True,
    ) -> List[B7PRODSecondsSignal]:
        ts = time.time() if now_ts is None else float(now_ts)
        with self._lock:
            states = list(self._pairs.values())
        signals: List[B7PRODSecondsSignal] = []
        for st in states:
            sig, _ = st.flush_if_expired(now_ts=ts, emit_signal=emit_signal)
            if sig is not None:
                signals.append(sig)
        return signals

    def reset(self, pair: Optional[str] = None) -> None:
        with self._lock:
            if pair is None:
                states = list(self._pairs.values())
            else:
                st = self._pairs.get(pair)
                states = [st] if st is not None else []
        for st in states:
            st.reset_cooldown()

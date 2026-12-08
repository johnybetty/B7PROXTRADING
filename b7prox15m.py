"""B7PROX15M - Quantum Flux Binary Options Sniper Edition (15m).

Pure-Python (zero external deps, Chaquopy-ready) engine calibrated for 15-minute
candles with 30m/45m expiry:
  - Preprocessing: 4-level Haar Wavelet Denoising (VisuShrink soft-thresholding)
  - Trend structure: EMA(8) / EMA(21) / EMA(34) on denoised close
  - Statistical stretch: SMA(50) +/- 2.3 * SD(50) Z-Score bands
  - Momentum & Volatility: RSI(14) extremes (<28 / >72) & 30/70 reclaim,
    ATR(14) > SMA(ATR, 20) * 0.85
  - Candle anatomy: solid body > 0.3 * ATR, close near high/low (20% wick zone)
"""
from collections import deque
from dataclasses import dataclass
import math
import time
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class B7PROX15MSignal:
    pair: str
    candle_id: int
    bucket_15m: int
    direction: str          # "BUY" | "SELL"
    duration_seconds: int   # 1800 (30m) | 2700 (45m)
    timeframe_label: str    # "M15"
    confidence: int         # 0..100
    pattern: str
    reason: str


@dataclass
class Candle15M:
    bucket_id: int
    open: float
    high: float
    low: float
    close: float
    ticks: int = 1


def _haar_wavelet_denoise(values: List[float], levels: int = 4) -> List[float]:
    """4-level Haar Discrete Wavelet Transform denoising with VisuShrink soft-thresholding."""
    n = len(values)
    if n < 4:
        return list(values)

    # Pad symmetrically to power of 2 so multi-level DWT works for any length
    pow2 = 1
    while pow2 < n:
        pow2 *= 2
    padded = list(values)
    while len(padded) < pow2:
        idx = len(padded) - n
        mirror_idx = max(0, n - 1 - (idx % n))
        padded.append(values[mirror_idx])

    max_lvl = min(levels, int(math.log2(pow2)))
    if max_lvl < 1:
        return list(values)

    approx = list(padded)
    details: List[List[float]] = []
    inv_sqrt2 = 1.0 / math.sqrt(2.0)

    for _ in range(max_lvl):
        half = len(approx) // 2
        next_approx = [0.0] * half
        detail = [0.0] * half
        for i in range(half):
            a = approx[2 * i]
            b = approx[2 * i + 1]
            next_approx[i] = (a + b) * inv_sqrt2
            detail[i] = (a - b) * inv_sqrt2
        details.append(detail)
        approx = next_approx

    # Estimate noise sigma from finest detail level (MAD / 0.6745)
    d1 = details[0]
    if d1:
        abs_d1 = sorted(abs(x) for x in d1)
        mid = len(abs_d1) // 2
        mad = abs_d1[mid] if len(abs_d1) % 2 == 1 else 0.5 * (abs_d1[mid - 1] + abs_d1[mid])
        sigma = mad / 0.6745
        thresh = sigma * math.sqrt(2.0 * math.log(max(2, pow2)))
    else:
        thresh = 0.0

    # Soft-threshold detail coefficients
    if thresh > 0.0:
        for lvl_idx, detail in enumerate(details):
            for i, val in enumerate(detail):
                if abs(val) <= thresh:
                    detail[i] = 0.0
                else:
                    detail[i] = math.copysign(abs(val) - thresh, val)

    # Inverse Haar DWT
    cur = approx
    for detail in reversed(details):
        reconstructed = [0.0] * (len(cur) * 2)
        for i in range(len(cur)):
            a = cur[i]
            d = detail[i]
            reconstructed[2 * i] = (a + d) * inv_sqrt2
            reconstructed[2 * i + 1] = (a - d) * inv_sqrt2
        cur = reconstructed

    return cur[:n]


def _ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    res = [values[0]]
    for v in values[1:]:
        res.append(v * k + res[-1] * (1.0 - k))
    return res


def _sma(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    return sum(values[-period:]) / float(period)


def _sd(values: List[float], period: int) -> Optional[float]:
    if len(values) < period:
        return None
    window = values[-period:]
    mean = sum(window) / float(period)
    var = sum((x - mean) ** 2 for x in window) / float(period)
    return math.sqrt(var)


def _rsi_series(values: List[float], period: int = 14) -> List[Optional[float]]:
    n = len(values)
    out: List[Optional[float]] = [None] * n
    if n < period + 1:
        return out

    gains = [max(b - a, 0.0) for a, b in zip(values[:-1], values[1:])]
    losses = [max(a - b, 0.0) for a, b in zip(values[:-1], values[1:])]

    avg_gain = sum(gains[:period]) / float(period)
    avg_loss = sum(losses[:period]) / float(period)

    def calc(g: float, l: float) -> float:
        if l == 0.0:
            return 100.0 if g > 0.0 else 50.0
        rs = g / l
        return 100.0 - (100.0 / (1.0 + rs))

    out[period] = calc(avg_gain, avg_loss)
    for i in range(period, len(gains)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / float(period)
        avg_loss = (avg_loss * (period - 1) + losses[i]) / float(period)
        out[i + 1] = calc(avg_gain, avg_loss)
    return out


def _atr_series(candles: List[Candle15M], period: int = 14) -> List[Optional[float]]:
    n = len(candles)
    out: List[Optional[float]] = [None] * n
    if n < period + 1:
        return out

    trs: List[float] = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev.close),
            abs(cur.low - prev.close),
        )
        trs.append(tr)

    atr_val = sum(trs[:period]) / float(period)
    out[period] = atr_val
    for i in range(period, len(trs)):
        atr_val = (atr_val * (period - 1) + trs[i]) / float(period)
        out[i + 1] = atr_val
    return out


class _PairQuantum15MState:
    """Per-pair 15m candle builder and Quantum Flux evaluator."""

    PERIOD_SECONDS = 900  # 15m chart timeframe
    MIN_CANDLES = 50      # Needed for SMA(50) & SD(50)

    def __init__(self, pair: str, cooldown_seconds: float = 900.0, max_candles: int = 200):
        self.pair = pair
        self.cooldown_seconds = cooldown_seconds
        self.candles: deque = deque(maxlen=max_candles)
        self.current: Optional[Candle15M] = None
        self.last_signal_ts: float = 0.0
        self.last_signal_bucket: Optional[int] = None
        self._last_eval_ts: float = 0.0
        self._last_eval_price: Optional[float] = None
        self._last_diag: Optional[dict] = None

    def update_tick(self, price: float, epoch_ts: float) -> None:
        bucket = int(epoch_ts // self.PERIOD_SECONDS) * self.PERIOD_SECONDS
        if self.current is None:
            self.current = Candle15M(bucket, price, price, price, price, 1)
            return
        if bucket > self.current.bucket_id:
            self.candles.append(self.current)
            self.current = Candle15M(bucket, price, price, price, price, 1)
        elif bucket == self.current.bucket_id:
            c = self.current
            if price > c.high:
                c.high = price
            if price < c.low:
                c.low = price
            c.close = price
            c.ticks += 1

    def _all_candles(self) -> List[Candle15M]:
        out = list(self.candles)
        if self.current is not None:
            out.append(self.current)
        return out

    def evaluate(self, price: float, epoch_ts: float, candle_id: int) -> Tuple[Optional[B7PROX15MSignal], dict]:
        all_c = self._all_candles()
        count = len(all_c)
        if count < self.MIN_CANDLES:
            diag = {
                "signal": "HOLD",
                "reason": f"B7PROX15M WARM-UP M15 ({count}/{self.MIN_CANDLES} candle)",
                "side": "NEUTRAL",
                "candles_m15": count,
            }
            return None, diag

        if (
            self._last_diag is not None
            and self._last_eval_price == price
            and (epoch_ts - self._last_eval_ts) < 0.5
        ):
            return None, self._last_diag

        raw_closes = [c.close for c in all_c]
        denoised = _haar_wavelet_denoise(raw_closes, levels=4)

        ema_fast = _ema(denoised, 8)[-1]
        ema_slow = _ema(denoised, 21)[-1]
        ema_trend = _ema(denoised, 34)[-1]

        rsi_vals = _rsi_series(denoised, 14)
        rsi = rsi_vals[-1]
        rsi_prev = rsi_vals[-2]

        atr_vals = _atr_series(all_c, 14)
        atr = atr_vals[-1]
        valid_atrs = [a for a in atr_vals if a is not None]
        atr_sma = _sma(valid_atrs, 20)

        sma_z = _sma(denoised, 50)
        sd_z = _sd(denoised, 50)

        if None in (rsi, rsi_prev, atr, atr_sma, sma_z, sd_z) or atr <= 0:
            diag = {
                "signal": "HOLD",
                "reason": f"B7PROX15M M15 INDIKATOR MENUNGGU DATA ({count})",
                "side": "NEUTRAL",
                "candles_m15": count,
            }
            self._last_eval_ts = epoch_ts
            self._last_eval_price = price
            self._last_diag = diag
            return None, diag

        has_volatility = atr > atr_sma * 0.85
        uptrend = ema_fast > ema_slow
        downtrend = ema_fast < ema_slow
        trend_aligned_up = ema_slow > ema_trend
        trend_aligned_down = ema_slow < ema_trend

        d_close = denoised[-1]
        zscore_extreme_high = d_close > (sma_z + sd_z * 2.3)
        zscore_extreme_low = d_close < (sma_z - sd_z * 2.3)

        rsi_oversold = rsi < 28.0
        rsi_overbought = rsi > 72.0
        rsi_cross_over_30 = (rsi_prev <= 30.0) and (rsi > 30.0)
        rsi_cross_under_70 = (rsi_prev >= 70.0) and (rsi < 70.0)

        last_c = all_c[-1]
        c_range = last_c.high - last_c.low
        body_size = abs(last_c.close - last_c.open)
        bullish_candle = last_c.close > last_c.open
        bearish_candle = last_c.close < last_c.open
        solid_body = body_size > atr * 0.3
        close_near_high = (c_range > 0) and (last_c.close > last_c.high - c_range * 0.2)
        close_near_low = (c_range > 0) and (last_c.close < last_c.low + c_range * 0.2)

        call_exhaustion = zscore_extreme_low and rsi_oversold and close_near_high and (not trend_aligned_down)
        call_reclaim = uptrend and trend_aligned_up and rsi_cross_over_30
        binary_call = has_volatility and solid_body and bullish_candle and (call_exhaustion or call_reclaim)

        put_exhaustion = zscore_extreme_high and rsi_overbought and close_near_low and (not trend_aligned_up)
        put_reclaim = downtrend and trend_aligned_down and rsi_cross_under_70
        binary_put = has_volatility and solid_body and bearish_candle and (put_exhaustion or put_reclaim)

        direction: Optional[str] = None
        pattern = "HOLD"
        expiry_sec = 1800  # Default 30 Menit (2x M15 candle)

        if binary_call:
            direction = "BUY"
            if call_exhaustion:
                pattern = "QF15M_ZSCORE_EXHAUSTION_CALL"
                expiry_sec = 2700  # 45 Menit (3x M15 candle) untuk pembalikan ekstrem
            else:
                pattern = "QF15M_RSI_RECLAIM_CALL"
                expiry_sec = 1800  # 30 Menit (2x M15 candle)
        elif binary_put:
            direction = "SELL"
            if put_exhaustion:
                pattern = "QF15M_ZSCORE_EXHAUSTION_PUT"
                expiry_sec = 2700
            else:
                pattern = "QF15M_RSI_RECLAIM_PUT"
                expiry_sec = 1800

        trend_lbl = "UP" if uptrend else ("DOWN" if downtrend else "FLAT")
        vol_lbl = "VOL_OK" if has_volatility else "LOW_VOL"
        reason = f"[M15] {pattern} | RSI:{rsi:.1f} | Trend:{trend_lbl} | {vol_lbl} | Exp:{expiry_sec // 60}m"
        side = direction if direction else ("BUY" if uptrend else ("SELL" if downtrend else "NEUTRAL"))

        diag = {
            "signal": direction or "HOLD",
            "reason": reason,
            "side": side,
            "candles_m15": count,
            "rsi": round(rsi, 1),
        }
        self._last_eval_ts = epoch_ts
        self._last_eval_price = price
        self._last_diag = diag

        bucket_15m = last_c.bucket_id
        if (
            direction is not None
            and (epoch_ts - self.last_signal_ts) >= self.cooldown_seconds
            and bucket_15m != self.last_signal_bucket
        ):
            self.last_signal_ts = epoch_ts
            self.last_signal_bucket = bucket_15m
            sig = B7PROX15MSignal(
                pair=self.pair,
                candle_id=candle_id,
                bucket_15m=bucket_15m,
                direction=direction,
                duration_seconds=expiry_sec,
                timeframe_label="M15",
                confidence=85 if "EXHAUSTION" in pattern else 80,
                pattern=pattern,
                reason=reason,
            )
            return sig, diag

        return None, diag

    def reset_cooldown(self) -> None:
        self.last_signal_ts = 0.0
        self.last_signal_bucket = None


class B7PROX15MManager:
    """Thread-friendly manager holding per-pair B7PROX15M state."""

    def __init__(self, cooldown_seconds: float = 900.0, max_candles: int = 200):
        self.cooldown_seconds = cooldown_seconds
        self.max_candles = max_candles
        self._pairs: Dict[str, _PairQuantum15MState] = {}

    def _get(self, pair: str) -> _PairQuantum15MState:
        st = self._pairs.get(pair)
        if st is None:
            st = _PairQuantum15MState(
                pair=pair,
                cooldown_seconds=self.cooldown_seconds,
                max_candles=self.max_candles,
            )
            self._pairs[pair] = st
        return st

    def warmup_tick(self, pair: str, price: float, epoch_ts: Optional[float] = None) -> None:
        if epoch_ts is None:
            epoch_ts = time.time()
        self._get(pair).update_tick(price=price, epoch_ts=epoch_ts)

    def tick(
        self,
        pair: str,
        price: float,
        candle_id: int,
        epoch_ts: Optional[float] = None,
    ) -> Tuple[Optional[B7PROX15MSignal], dict]:
        if epoch_ts is None:
            epoch_ts = time.time()
        st = self._get(pair)
        st.update_tick(price=price, epoch_ts=epoch_ts)
        return st.evaluate(price=price, epoch_ts=epoch_ts, candle_id=candle_id)

    def reset(self) -> None:
        for st in self._pairs.values():
            st.reset_cooldown()

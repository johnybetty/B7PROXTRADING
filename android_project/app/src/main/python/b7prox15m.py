"""B7PROX15M - Quantum Flux Binary Options Sniper Edition (15m).

Pure-Python (zero external deps, Chaquopy-ready) engine calibrated for 15-minute
candles with Parlay-friendly 5m/15m expiry and anti-repaint close confirmation:
  - Preprocessing: Haar Wavelet Denoising (VisuShrink soft-thresholding)
  - Trend structure: EMA(8) / EMA(21) / EMA(34) on denoised close
  - Statistical stretch: SMA(20) +/- 2.1 * SD(20) Z-Score bands (fast 22-candle warm-up)
  - Momentum & Volatility: RSI(14) extremes (<30 / >70) & pullback reclaim (45 / 55),
    ATR(14) > SMA(ATR, 14) * 0.80
  - Candle anatomy: solid body > 0.25 * ATR, close near high/low (30% wick zone)
  - Anti-repaint: evaluates confirmed closed M15 candle at the open of the new M15 bucket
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
    duration_seconds: int   # 300 (5m) | 900 (15m)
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


def _haar_wavelet_denoise(values: List[float], levels: int = 3) -> List[float]:
    """Haar Discrete Wavelet Transform denoising with VisuShrink soft-thresholding."""
    n = len(values)
    if n < 4:
        return list(values)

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

    d1 = details[0]
    if d1:
        abs_d1 = sorted(abs(x) for x in d1)
        mid = len(abs_d1) // 2
        mad = abs_d1[mid] if len(abs_d1) % 2 == 1 else 0.5 * (abs_d1[mid - 1] + abs_d1[mid])
        sigma = mad / 0.6745
        thresh = sigma * math.sqrt(2.0 * math.log(max(2, pow2)))
    else:
        thresh = 0.0

    if thresh > 0.0:
        for detail in details:
            for i, val in enumerate(detail):
                if abs(val) <= thresh:
                    detail[i] = 0.0
                else:
                    detail[i] = math.copysign(abs(val) - thresh, val)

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
    """Per-pair 15m candle builder and Quantum Flux evaluator (anti-repaint)."""

    PERIOD_SECONDS = 900  # 15m chart timeframe
    MIN_CANDLES = 22      # Fast warm-up: SMA(20)/SD(20) + RSI(14) + ATR(14)

    def __init__(self, pair: str, cooldown_seconds: float = 300.0, max_candles: int = 200):
        self.pair = pair
        self.cooldown_seconds = cooldown_seconds
        self.candles: deque = deque(maxlen=max_candles)
        self.current: Optional[Candle15M] = None
        self.last_signal_ts: float = 0.0
        self.last_signal_bucket: Optional[int] = None
        self._last_eval_ts: float = 0.0
        self._last_eval_price: Optional[float] = None
        self._last_diag: Optional[dict] = None
        self.seeded: bool = False

    def seed_candles(self, candle_dicts: List[dict]) -> int:
        """Seed historical closed M15 candles from broker/feed so warm-up is instant."""
        if not candle_dicts:
            return len(self.candles)
        by_bucket: Dict[int, Candle15M] = {}
        for c in list(self.candles):
            by_bucket[c.bucket_id] = c
        for item in candle_dicts:
            try:
                ts = float(item.get("created_at") or item.get("time") or item.get("timestamp") or 0)
                if ts > 1e12:
                    ts /= 1000.0
                if ts <= 0:
                    continue
                bucket = int(ts // self.PERIOD_SECONDS) * self.PERIOD_SECONDS
                o = float(item.get("open") or item.get("close") or 0)
                h = float(item.get("high") or o)
                l = float(item.get("low") or o)
                cl = float(item.get("close") or o)
                if cl <= 0:
                    continue
                by_bucket[bucket] = Candle15M(bucket, o, max(o, h, cl), min(o, l, cl), cl, 10)
            except Exception:
                continue

        if not by_bucket:
            return len(self.candles)

        sorted_buckets = sorted(by_bucket.keys())
        now_bucket = int(time.time() // self.PERIOD_SECONDS) * self.PERIOD_SECONDS
        self.candles.clear()
        for b in sorted_buckets:
            if b < now_bucket:
                self.candles.append(by_bucket[b])
            elif b == now_bucket and self.current is None:
                self.current = by_bucket[b]
        self.seeded = True
        self._last_diag = None
        return len(self.candles)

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

    def evaluate(self, price: float, epoch_ts: float, candle_id: int) -> Tuple[Optional[B7PROX15MSignal], dict]:
        # Gunakan hanya candle M15 yang SUDAH CLOSE agar anti-repaint 100%
        closed_c = list(self.candles)
        count = len(closed_c)
        if count < self.MIN_CANDLES:
            diag = {
                "signal": "HOLD",
                "reason": f"B7PROX15M WARM-UP M15 ({count}/{self.MIN_CANDLES} closed)",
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

        raw_closes = [c.close for c in closed_c]
        denoised = _haar_wavelet_denoise(raw_closes, levels=3)

        ema_fast_s = _ema(denoised, 8)
        ema_slow_s = _ema(denoised, 21)
        ema_trend_s = _ema(denoised, 34)
        ema_fast = ema_fast_s[-1]
        ema_slow = ema_slow_s[-1]
        ema_trend = ema_trend_s[-1]
        ema_fast_prev = ema_fast_s[-2]
        ema_slow_prev = ema_slow_s[-2]

        rsi_vals = _rsi_series(denoised, 14)
        rsi = rsi_vals[-1]
        rsi_prev = rsi_vals[-2]

        atr_vals = _atr_series(closed_c, 14)
        atr = atr_vals[-1]
        valid_atrs = [a for a in atr_vals if a is not None]
        atr_sma = _sma(valid_atrs, min(14, len(valid_atrs))) if valid_atrs else None

        sma_z = _sma(denoised, 20)
        sd_z = _sd(denoised, 20)

        if None in (rsi, rsi_prev, atr, atr_sma, sma_z, sd_z) or atr <= 0:
            diag = {
                "signal": "HOLD",
                "reason": f"B7PROX15M M15 MENUNGGU INDIKATOR ({count})",
                "side": "NEUTRAL",
                "candles_m15": count,
            }
            self._last_eval_ts = epoch_ts
            self._last_eval_price = price
            self._last_diag = diag
            return None, diag

        has_volatility = atr >= atr_sma * 0.80
        uptrend = ema_fast > ema_slow
        downtrend = ema_fast < ema_slow
        trend_aligned_up = ema_slow >= ema_trend
        trend_aligned_down = ema_slow <= ema_trend

        d_close = denoised[-1]
        zscore_extreme_high = d_close > (sma_z + sd_z * 2.1)
        zscore_extreme_low = d_close < (sma_z - sd_z * 2.1)

        rsi_oversold = rsi < 30.0
        rsi_overbought = rsi > 70.0
        # Pullback continuation (sehat untuk Parlay): RSI memantul dari zona pullback 45/55 atau EMA8 cross EMA21
        rsi_pullback_up = (rsi_prev < 45.0) and (rsi >= 45.0) and (rsi < 68.0)
        rsi_pullback_dn = (rsi_prev > 55.0) and (rsi <= 55.0) and (rsi > 32.0)
        ema_cross_up = (ema_fast_prev <= ema_slow_prev) and (ema_fast > ema_slow) and (50.0 <= rsi < 68.0)
        ema_cross_dn = (ema_fast_prev >= ema_slow_prev) and (ema_fast < ema_slow) and (32.0 < rsi <= 50.0)

        last_c = closed_c[-1]
        c_range = last_c.high - last_c.low
        body_size = abs(last_c.close - last_c.open)
        bullish_candle = last_c.close > last_c.open
        bearish_candle = last_c.close < last_c.open
        solid_body = body_size > atr * 0.25
        close_near_high = (c_range > 0) and (last_c.close >= last_c.high - c_range * 0.30)
        close_near_low = (c_range > 0) and (last_c.close <= last_c.low + c_range * 0.30)

        # Exhaustion (mean-reversion ekstrem) tidak diblokir oleh trend_aligned_down/up
        call_exhaustion = zscore_extreme_low and rsi_oversold and close_near_high
        call_reclaim = (uptrend and trend_aligned_up and rsi_pullback_up) or ema_cross_up
        binary_call = has_volatility and solid_body and bullish_candle and (call_exhaustion or call_reclaim)

        put_exhaustion = zscore_extreme_high and rsi_overbought and close_near_low
        put_reclaim = (downtrend and trend_aligned_down and rsi_pullback_dn) or ema_cross_dn
        binary_put = has_volatility and solid_body and bearish_candle and (put_exhaustion or put_reclaim)

        direction: Optional[str] = None
        pattern = "HOLD"
        expiry_sec = 300  # Default 5 Menit (Parlay-friendly & didukung mayoritas aset turbo)

        if binary_call:
            direction = "BUY"
            if call_exhaustion:
                pattern = "QF15M_ZSCORE_EXHAUSTION_CALL"
                expiry_sec = 900  # 15 Menit (1x M15 candle) untuk pembalikan ekstrem
            else:
                pattern = "QF15M_RSI_RECLAIM_CALL"
                expiry_sec = 300  # 5 Menit untuk kelanjutan tren (cocok untuk Parlay)
        elif binary_put:
            direction = "SELL"
            if put_exhaustion:
                pattern = "QF15M_ZSCORE_EXHAUSTION_PUT"
                expiry_sec = 900
            else:
                pattern = "QF15M_RSI_RECLAIM_PUT"
                expiry_sec = 300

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

        # Hanya eksekusi di awal pembukaan candle M15 baru (<= 45 detik pertama setelah candle sebelumnya close)
        cur_bucket = self.current.bucket_id if self.current is not None else (int(epoch_ts // self.PERIOD_SECONDS) * self.PERIOD_SECONDS)
        sec_in_bucket = epoch_ts - cur_bucket
        closed_bucket_id = last_c.bucket_id

        if (
            direction is not None
            and sec_in_bucket <= 45.0
            and (epoch_ts - self.last_signal_ts) >= self.cooldown_seconds
            and closed_bucket_id != self.last_signal_bucket
        ):
            self.last_signal_ts = epoch_ts
            self.last_signal_bucket = closed_bucket_id
            sig = B7PROX15MSignal(
                pair=self.pair,
                candle_id=candle_id,
                bucket_15m=closed_bucket_id,
                direction=direction,
                duration_seconds=expiry_sec,
                timeframe_label="M15",
                confidence=86 if "EXHAUSTION" in pattern else 82,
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

    def __init__(self, cooldown_seconds: float = 300.0, max_candles: int = 200):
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

    def is_seeded(self, pair: str) -> bool:
        st = self._pairs.get(pair)
        return bool(st and st.seeded)

    def seed_candles(self, pair: str, candle_dicts: List[dict]) -> int:
        return self._get(pair).seed_candles(candle_dicts)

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

    def reset(self, pair: Optional[str] = None) -> None:
        if pair is None:
            for st in self._pairs.values():
                st.reset_cooldown()
        else:
            st = self._pairs.get(pair)
            if st is not None:
                st.reset_cooldown()

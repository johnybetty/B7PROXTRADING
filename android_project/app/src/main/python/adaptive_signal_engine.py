"""Adaptive Multi-Timeframe Confluence Signal Engine (Parlay / Compounding Optimized).

Pure-Python (zero external deps, Chaquopy-ready) engine that aggregates live ticks
into M1 (60s), M2 (120s), M3 (180s), and M5 (300s) OHLC candles, scores technical
confluence (EMA9/EMA21, RSI14, Bollinger Bands, ATR, Candle Structure, Multi-TF),
and automatically selects the optimal expiration timeframe (60s/120s/180s/300s).
"""
from collections import deque
from dataclasses import dataclass
import math
import time
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class AdaptiveSignal:
    pair: str
    candle_id: int
    direction: str          # "BUY" | "SELL"
    duration_seconds: int   # 60 | 120 | 180 | 300
    timeframe_label: str    # "M1" | "M2" | "M3" | "M5"
    confidence: int         # 0..100
    pattern: str            # e.g. "ADAPTIVE_M3"
    reason: str


@dataclass
class Candle:
    bucket_id: int
    open: float
    high: float
    low: float
    close: float
    ticks: int = 1


class _TimeframeSeries:
    def __init__(self, period_seconds: int, max_candles: int = 120):
        self.period = period_seconds
        self.candles: deque = deque(maxlen=max_candles)
        self.current: Optional[Candle] = None

    def update(self, epoch_ts: float, price: float) -> None:
        bucket = int(epoch_ts // self.period) * self.period
        if self.current is None:
            self.current = Candle(bucket, price, price, price, price, 1)
            return
        if bucket > self.current.bucket_id:
            self.candles.append(self.current)
            self.current = Candle(bucket, price, price, price, price, 1)
        elif bucket == self.current.bucket_id:
            c = self.current
            if price > c.high:
                c.high = price
            if price < c.low:
                c.low = price
            c.close = price
            c.ticks += 1

    def closes(self, include_current: bool = True) -> List[float]:
        out = [c.close for c in self.candles]
        if include_current and self.current is not None:
            out.append(self.current.close)
        return out

    def all_candles(self, include_current: bool = True) -> List[Candle]:
        out = list(self.candles)
        if include_current and self.current is not None:
            out.append(self.current)
        return out


def _ema(values: List[float], period: int) -> List[float]:
    if not values:
        return []
    k = 2.0 / (period + 1.0)
    res = [values[0]]
    for v in values[1:]:
        res.append(v * k + res[-1] * (1.0 - k))
    return res


def _rsi(values: List[float], period: int = 14) -> Optional[float]:
    if len(values) < period + 1:
        return None
    # Wilder's smoothed RSI across full available history for accuracy
    gains = []
    losses = []
    for a, b in zip(values[:-1], values[1:]):
        diff = b - a
        gains.append(max(diff, 0.0))
        losses.append(max(-diff, 0.0))
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for g, l in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0.0:
        return 100.0 if avg_gain > 0.0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))


def _bollinger(values: List[float], period: int = 20, num_std: float = 2.0) -> Optional[Tuple[float, float, float]]:
    if len(values) < period:
        return None
    window = values[-period:]
    mid = sum(window) / period
    var = sum((x - mid) ** 2 for x in window) / period
    std = math.sqrt(var)
    return (mid - num_std * std, mid, mid + num_std * std)


def _atr(candles: List[Candle], period: int = 14) -> Optional[float]:
    if len(candles) < period + 1:
        return None
    trs = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev.close),
            abs(cur.low - prev.close),
        )
        trs.append(tr)
    if len(trs) < period:
        return None
    atr_val = sum(trs[:period]) / period
    for tr in trs[period:]:
        atr_val = (atr_val * (period - 1) + tr) / period
    return atr_val


class PairAdaptiveAnalyzer:
    """Maintains M1/M2/M3/M5 candles for one pair and picks the best timeframe + signal."""

    TIMEFRAMES = (
        (60, "M1"),
        (120, "M2"),
        (180, "M3"),
        (300, "M5"),
    )

    def __init__(self, pair: str, min_confidence: int = 75, cooldown_seconds: float = 45.0):
        self.pair = pair
        self.min_confidence = min_confidence
        self.cooldown_seconds = cooldown_seconds
        self.series: Dict[int, _TimeframeSeries] = {
            sec: _TimeframeSeries(sec) for sec, _ in self.TIMEFRAMES
        }
        self.recent_ticks: deque = deque(maxlen=180)
        self.last_signal_ts: float = 0.0
        self.last_candle_id: Optional[int] = None
        self._last_eval_ts: float = 0.0
        self._last_eval_price: Optional[float] = None
        self._last_diag: Optional[dict] = None

    def on_tick(self, price: float, epoch_ts: Optional[float] = None, candle_id: Optional[int] = None) -> Tuple[Optional[AdaptiveSignal], dict]:
        if epoch_ts is None:
            epoch_ts = time.time()
        if candle_id is None:
            candle_id = int(epoch_ts // 60) * 60

        self.recent_ticks.append((epoch_ts, price))
        for sec, _ in self.TIMEFRAMES:
            self.series[sec].update(epoch_ts, price)

        # Fast-path: skip redundant indicator recomputation when price is unchanged within 250ms
        if (
            self._last_diag is not None
            and self._last_eval_price == price
            and (epoch_ts - self._last_eval_ts) < 0.25
        ):
            return None, self._last_diag

        # Evaluate only on reasonable entry window or sufficient history
        diag = self._analyze_all_timeframes(price)
        self._last_eval_ts = epoch_ts
        self._last_eval_price = price
        self._last_diag = diag
        best = diag.get("best")

        if (
            best is not None
            and best["confidence"] >= self.min_confidence
            and (epoch_ts - self.last_signal_ts) >= self.cooldown_seconds
            and candle_id != self.last_candle_id
        ):
            self.last_signal_ts = epoch_ts
            self.last_candle_id = candle_id
            sig = AdaptiveSignal(
                pair=self.pair,
                candle_id=candle_id,
                direction=best["direction"],
                duration_seconds=best["duration_seconds"],
                timeframe_label=best["timeframe_label"],
                confidence=best["confidence"],
                pattern=f"ADAPTIVE_{best['timeframe_label']}",
                reason=best["reason"],
            )
            return sig, diag

        return None, diag

    def _score_timeframe(self, duration_sec: int, label: str, price: float) -> Optional[dict]:
        ts = self.series[duration_sec]
        candles = ts.all_candles(include_current=True)
        closes = [c.close for c in candles]

        # Need enough history for EMA21 + RSI14 + BB20
        if len(closes) < 22:
            return None

        ema9 = _ema(closes, 9)
        ema21 = _ema(closes, 21)
        rsi = _rsi(closes, 14)
        bb = _bollinger(closes, 20, 2.0)
        atr = _atr(candles, 14)

        if rsi is None or bb is None or atr is None or atr <= 0:
            return None

        bb_low, bb_mid, bb_high = bb
        bb_width = (bb_high - bb_low) / max(bb_mid, 1e-12)
        # Skip dead/flat markets with virtually zero volatility
        if bb_width < 1e-5:
            return None

        ema_diff = ema9[-1] - ema21[-1]
        ema_prev_diff = ema9[-2] - ema21[-2]
        ema_slope = ema9[-1] - ema9[-3]
        ema_sep_strong = abs(ema_diff) >= (0.12 * atr)

        buy_score = 0
        sell_score = 0
        reasons_buy = []
        reasons_sell = []

        # 1. Trend Alignment (EMA9 vs EMA21 + ATR-normalized separation + slope) -> up to 35 pts
        if ema_diff > 0 and ema_slope > 0:
            buy_score += 25 if ema_sep_strong else 14
            reasons_buy.append("EMA9>EMA21" if ema_sep_strong else "EMA9>EMA21(weak)")
            if ema_diff > ema_prev_diff:
                buy_score += 10
                reasons_buy.append("TrendExp+")
        elif ema_diff < 0 and ema_slope < 0:
            sell_score += 25 if ema_sep_strong else 14
            reasons_sell.append("EMA9<EMA21" if ema_sep_strong else "EMA9<EMA21(weak)")
            if ema_diff < ema_prev_diff:
                sell_score += 10
                reasons_sell.append("TrendExp-")

        # 2. RSI Momentum & Exhaustion Filter -> up to 25 pts
        if 52 <= rsi <= 68:
            buy_score += 25
            reasons_buy.append(f"RSI={rsi:.1f}")
        elif 68 < rsi <= 73:
            buy_score += 12
            reasons_buy.append(f"RSI_HI={rsi:.1f}")
        elif rsi < 28:
            # Oversold bounce candidate
            buy_score += 20
            reasons_buy.append(f"RSI_OS={rsi:.1f}")
        elif rsi > 76:
            # Avoid chasing extreme overbought tops
            buy_score = max(0, buy_score - 15)

        if 32 <= rsi <= 48:
            sell_score += 25
            reasons_sell.append(f"RSI={rsi:.1f}")
        elif 27 <= rsi < 32:
            sell_score += 12
            reasons_sell.append(f"RSI_LO={rsi:.1f}")
        elif rsi > 72:
            # Overbought reversal candidate
            sell_score += 20
            reasons_sell.append(f"RSI_OB={rsi:.1f}")
        elif rsi < 24:
            # Avoid chasing extreme oversold bottoms
            sell_score = max(0, sell_score - 15)

        # 3. Bollinger Band Position (Pullback / Breakout) -> up to 20 pts
        if bb_mid < price < bb_high and ema_diff > 0:
            buy_score += 20
            reasons_buy.append("BB_BullZone")
        elif price <= bb_low:
            buy_score += 15
            reasons_buy.append("BB_LowerTouch")

        if bb_low < price < bb_mid and ema_diff < 0:
            sell_score += 20
            reasons_sell.append("BB_BearZone")
        elif price >= bb_high:
            sell_score += 15
            reasons_sell.append("BB_UpperTouch")

        # 4. Candle Structure & Rejection Wick Filter -> up to 20 pts
        last_c = candles[-1]
        prev_c = candles[-2]
        body = abs(last_c.close - last_c.open)
        rng = max(last_c.high - last_c.low, 1e-12)
        lower_wick = min(last_c.open, last_c.close) - last_c.low
        upper_wick = last_c.high - max(last_c.open, last_c.close)

        if last_c.close > last_c.open and (body / rng >= 0.45 or lower_wick > body * 1.2):
            buy_score += 15
            reasons_buy.append("BullCandle")
        if last_c.close > prev_c.high:
            buy_score += 5
        # Penalize buying into heavy upper rejection wick
        if upper_wick > body * 1.5 and (upper_wick / rng) >= 0.45:
            buy_score = max(0, buy_score - 10)

        if last_c.close < last_c.open and (body / rng >= 0.45 or upper_wick > body * 1.2):
            sell_score += 15
            reasons_sell.append("BearCandle")
        if last_c.close < prev_c.low:
            sell_score += 5
        # Penalize selling into heavy lower rejection wick
        if lower_wick > body * 1.5 and (lower_wick / rng) >= 0.45:
            sell_score = max(0, sell_score - 10)

        # 5. Micro-tick momentum confirmation (last 10 seconds) -> +/- 5 pts
        if len(self.recent_ticks) >= 4:
            latest_ts = self.recent_ticks[-1][0]
            window_ticks = [p for t, p in self.recent_ticks if (latest_ts - t) <= 10.0]
            if len(window_ticks) >= 3:
                micro_delta = window_ticks[-1] - window_ticks[0]
                if micro_delta > 0:
                    buy_score += 5
                    sell_score = max(0, sell_score - 5)
                elif micro_delta < 0:
                    sell_score += 5
                    buy_score = max(0, buy_score - 5)

        if buy_score >= sell_score:
            direction = "BUY"
            score = buy_score
            reasons = reasons_buy
        else:
            direction = "SELL"
            score = sell_score
            reasons = reasons_sell

        return {
            "duration_seconds": duration_sec,
            "timeframe_label": label,
            "direction": direction,
            "confidence": min(100, score),
            "rsi": round(rsi, 1),
            "reason": f"[{label}] " + "+".join(reasons) + f" ({min(100, score)}%)",
        }

    def _analyze_all_timeframes(self, price: float) -> dict:
        candidates = []
        for sec, label in self.TIMEFRAMES:
            scored = self._score_timeframe(sec, label, price)
            if scored is not None:
                candidates.append(scored)

        if not candidates:
            m1_len = len(self.series[60].all_candles(True))
            return {
                "status": "WARMING_UP",
                "candles_m1": m1_len,
                "needed_m1": 22,
                "best": None,
            }

        # Multi-timeframe confluence: +5 if higher TF (M3/M5) agrees, -10 if M3/M5 strongly opposes
        higher_strong = [c for c in candidates if c["duration_seconds"] >= 180 and c["confidence"] >= 60]
        higher_dirs = {c["direction"] for c in higher_strong}
        for c in candidates:
            if c["direction"] in higher_dirs:
                c["confidence"] = min(100, c["confidence"] + 5)
            elif higher_dirs and c["duration_seconds"] < 180:
                c["confidence"] = max(0, c["confidence"] - 10)

        best = max(candidates, key=lambda x: (x["confidence"], x["duration_seconds"]))
        return {
            "status": "READY",
            "best": best,
            "all": candidates,
        }


class AdaptiveEngineManager:
    """Thread-friendly manager holding one PairAdaptiveAnalyzer per trading pair."""

    def __init__(self, min_confidence: int = 75, cooldown_seconds: float = 45.0):
        self.min_confidence = min_confidence
        self.cooldown_seconds = cooldown_seconds
        self._analyzers: Dict[str, PairAdaptiveAnalyzer] = {}

    def tick(self, pair: str, price: float, epoch_ts: Optional[float] = None, candle_id: Optional[int] = None) -> Tuple[Optional[AdaptiveSignal], dict]:
        analyzer = self._analyzers.get(pair)
        if analyzer is None:
            analyzer = PairAdaptiveAnalyzer(
                pair=pair,
                min_confidence=self.min_confidence,
                cooldown_seconds=self.cooldown_seconds,
            )
            self._analyzers[pair] = analyzer
        return analyzer.on_tick(price=price, epoch_ts=epoch_ts, candle_id=candle_id)

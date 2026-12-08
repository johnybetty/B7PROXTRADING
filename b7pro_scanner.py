"""B7PROScanner - Pattern & Price Action Micro-Structure Signal Engine.

Pure-Python (zero external deps, Chaquopy-ready) port of BBEngine.
Analyzes 30-candle OHLC windows with:
  - EMA(5) / EMA(14) trend, 3-bar momentum, 3-bar body pattern, S/R position
  - Historical multi-horizon (3..10 bar) normalized candle feature matching
  - 13+ named Price Action patterns (Engulfing, Marubozu, Doji, Hammer/Pin Bar,
    Shooting Star, Inside Bar, Morning/Evening Star, False Breakout, Tweezer,
    Pullback, Retest)
  - 5-segment intra-candle micro-tick momentum confirmation
  - Market regime classification (Trend, Breakout, Reversal, Sideways, Overextended)
"""
from collections import deque
from dataclasses import dataclass
import time
from typing import Any, Dict, List, Optional, Tuple


def _clamp(x: float) -> float:
    return max(-1.0, min(1.0, x))


def _sign(x: float) -> int:
    if x > 0:
        return 1
    if x < 0:
        return -1
    return 0


def _get_val(obj: Any, key: str, default: Any = 0.0) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


@dataclass(frozen=True)
class B7PROSignal:
    pair: str
    candle_id: int
    direction: str          # "BUY" | "SELL"
    duration_seconds: int   # 60
    timeframe_label: str    # "M1"
    confidence: int         # 0..100
    pattern: str
    reason: str
    market: str


class B7PROScanner:
    """Core B7PROScanner engine (stateless scan over OHLC candles + current ticks)."""

    @staticmethod
    def feature(candles: List[dict]) -> List[float]:
        out: List[float] = []
        for k in candles:
            o = float(k["o"])
            h = float(k["h"])
            l = float(k["l"])
            c = float(k["c"])
            r = (h - l) or 1.0
            out.append((c - o) / r)
            out.append((h - max(o, c)) / r)
            out.append((min(o, c) - l) / r)
        return out

    @staticmethod
    def price_action(x: List[dict], avg: float, trend: float) -> dict:
        k = x[-1]
        p = x[-2]
        q = x[-3]

        ko, kh, kl, kc = float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"])
        po, ph, pl, pc = float(p["o"]), float(p["h"]), float(p["l"]), float(p["c"])
        qo, qc = float(q["o"]), float(q["c"])

        r = kh - kl
        body = abs(kc - ko)
        d = _sign(kc - ko)
        up = kh - max(ko, kc)
        dn = min(ko, kc) - kl

        hits: List[dict] = []

        def add(name: str, direction: int, n: int, strength: float) -> None:
            hits.append({
                "name": name,
                "dir": direction,
                "strength": strength,
                "from": x[-n]["m"],
                "to": k["m"],
            })

        def c_sign(v: dict) -> int:
            return _sign(float(v["c"]) - float(v["o"]))

        def c_size(v: dict) -> float:
            return abs(float(v["c"]) - float(v["o"]))

        prior = x[-12:-1]
        hi = max(float(v["h"]) for v in prior)
        lo = min(float(v["l"]) for v in prior)

        if not r:
            return {"hits": hits, "adjust": 0.0, "damp": 0.0}

        if (
            d
            and c_sign(p) == -d
            and min(ko, kc) <= min(po, pc)
            and max(ko, kc) >= max(po, pc)
            and body >= 0.35 * avg
            and body > c_size(p)
        ):
            add("Bullish Engulfing" if d > 0 else "Bearish Engulfing", d, 2, 0.12)

        if (
            d
            and body / r >= 0.85
            and up / r <= 0.1
            and dn / r <= 0.1
            and body >= 0.65 * avg
        ):
            add("Bullish Marubozu" if d > 0 else "Bearish Marubozu", d, 1, 0.09)

        if body / r <= 0.1:
            add("Doji", 0, 1, 0.08)
        elif dn >= 2 * body and up <= 0.3 * r and dn >= 0.55 * r:
            add("Hammer" if trend < 0 else "Bullish Pin Bar", 1, 1, 0.08)
        elif up >= 2 * body and dn <= 0.3 * r and up >= 0.55 * r:
            add("Shooting Star" if trend > 0 else "Bearish Pin Bar", -1, 1, 0.08)

        if kh < ph and kl > pl:
            add("Inside Bar", 0, 2, 0.05)

        if (
            c_sign(q) == -d
            and d
            and c_size(q) >= 0.5 * avg
            and c_size(p) <= 0.3 * avg
            and body >= 0.5 * avg
            and d * (kc - (qo + qc) / 2.0) > 0
        ):
            add("Morning Star" if d > 0 else "Evening Star", d, 3, 0.12)

        if kh > hi and kc < hi and up >= 0.3 * r:
            add("Bearish False Breakout", -1, 1, 0.13)
        if kl < lo and kc > lo and dn >= 0.3 * r:
            add("Bullish False Breakout", 1, 1, 0.13)

        if c_sign(p) > 0 and d < 0 and abs(kh - ph) <= 0.08 * avg:
            add("Tweezer Top", -1, 2, 0.07)
        if c_sign(p) < 0 and d > 0 and abs(kl - pl) <= 0.08 * avg:
            add("Tweezer Bottom", 1, 2, 0.07)

        earlier = x[-9:-3]
        slope = float(earlier[-1]["c"]) - float(earlier[0]["c"])
        if (
            d
            and d * slope > avg
            and c_sign(p) == -d
            and d * (kc - po) > 0
            and d * (pc - float(earlier[0]["c"])) > 0
        ):
            add("Bullish Pullback" if d > 0 else "Bearish Pullback", d, 4, 0.12)

        old = x[-14:-3]
        res = max(float(v["h"]) for v in old)
        sup = min(float(v["l"]) for v in old)
        if qc > res and pl <= res + 0.2 * avg and pc >= res - 0.1 * avg and kc > res and d > 0:
            add("Bullish Retest", 1, 3, 0.12)
        if qc < sup and ph >= sup - 0.2 * avg and pc <= sup + 0.1 * avg and kc < sup and d < 0:
            add("Bearish Retest", -1, 3, 0.12)

        hits.sort(key=lambda item: item["strength"], reverse=True)
        pos = max([0.0] + [v["strength"] for v in hits if v["dir"] > 0])
        neg = max([0.0] + [v["strength"] for v in hits if v["dir"] < 0])
        damp = max([0.0] + [v["strength"] for v in hits if not v["dir"]])
        return {
            "hits": hits,
            "adjust": pos - neg,
            "damp": damp,
        }

    @classmethod
    def scan(cls, a: List[dict], ticks: Optional[List[dict]] = None) -> dict:
        if ticks is None:
            ticks = []
        if len(a) < 30:
            return {
                "signal": "WAIT",
                "score": 0,
                "market": "Need 30 candles",
                "matches": 0,
            }

        x = a[-30:]
        avg = sum(float(k["h"]) - float(k["l"]) for k in x) / 30.0
        if not avg:
            return {
                "signal": "WAIT",
                "score": 0,
                "market": "Flat",
                "matches": 0,
            }

        def ema(n: int) -> float:
            s = float(x[0]["c"])
            alpha = 2.0 / (n + 1.0)
            for k in x[1:]:
                s = s + (float(k["c"]) - s) * alpha
            return s

        trend = _clamp((ema(5) - ema(14)) / avg)
        mom = _clamp((float(x[29]["c"]) - float(x[26]["c"])) / (2.0 * avg))
        pattern = sum(
            (float(k["c"]) - float(k["o"])) / ((float(k["h"]) - float(k["l"])) or 1.0)
            for k in x[-3:]
        ) / 3.0

        hi = max(float(k["h"]) for k in x[:-1])
        lo = min(float(k["l"]) for k in x[:-1])
        sr = _clamp((2.0 * float(x[29]["c"]) - hi - lo) / ((hi - lo) or 1.0))

        best: List[dict] = []
        len_a = len(a)
        for n in range(3, 11):
            f = cls.feature(a[-n:])
            f_len = len(f)
            for i in range(n, len_a - 30):
                w = a[i - n : i + 1]
                if any(j > 0 and w[j]["m"] != w[j - 1]["m"] + 1 for j in range(len(w))):
                    continue
                g = cls.feature(w[:-1])
                dist = sum(abs(f[j] - g[j]) for j in range(f_len)) / f_len
                if dist < 0.15:
                    best.append({
                        "dist": dist,
                        "i": i,
                        "dir": _sign(float(a[i]["c"]) - float(a[i]["o"])),
                    })

        best.sort(key=lambda item: item["dist"])
        seen = set()
        dedup: List[dict] = []
        for item in best:
            if item["i"] not in seen:
                seen.add(item["i"])
                dedup.append(item)
                if len(dedup) >= 50:
                    break
        best = dedup

        hist = (sum(item["dir"] for item in best) / len(best)) if len(best) >= 15 else None
        base = (
            25.0 * trend
            + 20.0 * mom
            + 20.0 * pattern
            + 15.0 * sr
            + (0.0 if hist is None else 20.0 * hist)
        ) / (80.0 if hist is None else 100.0)

        k = x[29]
        ko, kh, kl, kc = float(k["o"]), float(k["h"]), float(k["l"]), float(k["c"])
        body = (kc - ko) / avg
        upper = (kh - max(ko, kc)) / avg
        lower = (min(ko, kc) - kl) / avg
        near = sr
        breakout = kc > hi or kc < lo

        mode = "Trend"
        raw = base

        segments: List[Optional[float]] = [None] * 5
        km_base = int(k["m"]) * 10000
        for t in ticks:
            idx = int((int(t["time"]) - km_base) // 2000)
            if 0 <= idx < 5:
                segments[idx] = float(t["price"])

        micro = (
            _clamp((segments[4] - segments[2]) / avg)
            if all(v is not None for v in segments)
            else None
        )

        if breakout:
            mode = "Breakout"
            raw = 0.55 * base + 0.45 * _clamp(body)
        elif abs(trend) > 0.25 and (
            (trend > 0 and upper > 0.45 and body < 0.25)
            or (trend < 0 and lower > 0.45 and body > -0.25)
        ):
            mode = "Reversal"
            raw = 0.65 * _clamp(lower - upper) + 0.35 * _clamp(body)
        elif abs(trend) < 0.25:
            mode = "Sideways"
            raw = 0.65 * _clamp(-near) + 0.35 * _clamp(lower - upper)
            if abs(near) < 0.35:
                raw = 0.0

        if micro is not None:
            raw = 0.85 * raw + 0.15 * micro

        pa = cls.price_action(x, avg, trend)
        primary = _clamp(pa["adjust"] / 0.13)
        context = raw

        extended_context = (
            (kh - kl > 3.5 * avg)
            or (
                mode == "Trend"
                and context != 0
                and all(_sign(float(v["c"]) - float(v["o"])) == _sign(context) for v in x[-5:])
                and abs(float(x[29]["c"]) - float(x[24]["c"])) > 3.0 * avg
            )
        )

        raw = (
            context
            if primary == 0
            else _sign(primary) * max(0.0, 0.75 * abs(primary) + 0.25 * context * _sign(primary))
        )
        raw = _clamp(raw * (1.0 - (pa.get("damp") or 0.0)))

        exhausted = (
            (kh - kl > 3.5 * avg)
            or (
                mode == "Trend"
                and all(_sign(float(v["c"]) - float(v["o"])) == _sign(raw) for v in x[-5:])
                and abs(float(x[29]["c"]) - float(x[24]["c"])) > 3.0 * avg
            )
        )

        score = round(abs(_clamp(raw)) * 100)
        if score >= 45:
            signal = "BUY" if raw > 0 else "SELL"
        elif score >= 25:
            signal = "POTENSI BUY" if raw > 0 else "POTENSI SELL"
        else:
            signal = "WAIT"

        return {
            "signal": signal,
            "score": score,
            "market": "Overextended" if (exhausted or extended_context) else mode,
            "matches": len(best),
            "history": hist is not None,
            "micro": micro is not None,
            "pricePatterns": pa["hits"],
        }


class _PairScannerState:
    """Per-pair candle & micro-tick buffer for B7PROScanner."""

    def __init__(self, pair: str, cooldown_seconds: float = 45.0, max_candles: int = 240):
        self.pair = pair
        self.cooldown_seconds = cooldown_seconds
        self.candles: deque = deque(maxlen=max_candles)
        self.current_ticks: List[dict] = []
        self.current_candle_id: Optional[int] = None
        self.last_signal_ts: float = 0.0
        self.last_signal_candle_id: Optional[int] = None
        self._last_scan_ts: float = 0.0
        self._last_scan_price: Optional[float] = None
        self._last_result: Optional[dict] = None

    def update_tick(self, price: float, sec: float, candle_id: int) -> None:
        m_idx = int(candle_id // 60)
        if self.current_candle_id is None or candle_id > self.current_candle_id:
            self.current_candle_id = candle_id
            self.current_ticks = []
            self.candles.append({
                "o": price,
                "h": price,
                "l": price,
                "c": price,
                "m": m_idx,
            })
        elif candle_id == self.current_candle_id and self.candles:
            c = self.candles[-1]
            if price > c["h"]:
                c["h"] = price
            if price < c["l"]:
                c["l"] = price
            c["c"] = price

        # Map 60s candle progress (0..60s) into 5 equal segments (2000ms each in 10s-scaled space)
        seg_idx = min(4, max(0, int(sec // 12.0)))
        self.current_ticks.append({
            "time": m_idx * 10000 + seg_idx * 2000,
            "price": price,
        })

    def evaluate(
        self,
        price: float,
        sec: float,
        candle_id: int,
        epoch_ts: float,
    ) -> Tuple[Optional[B7PROSignal], dict]:
        candle_count = len(self.candles)
        if candle_count < 30:
            diag = {
                "signal": "WAIT",
                "score": 0,
                "market": f"WARM-UP ({candle_count}/30)",
                "matches": 0,
                "reason": f"B7PROScanner WARM-UP ({candle_count}/30 candle)",
                "side": "NEUTRAL",
            }
            return None, diag

        # Throttle identical-price re-scans within 250ms
        if (
            self._last_result is not None
            and self._last_scan_price == price
            and (epoch_ts - self._last_scan_ts) < 0.25
        ):
            res = self._last_result
        else:
            res = B7PROScanner.scan(list(self.candles), self.current_ticks)
            self._last_scan_ts = epoch_ts
            self._last_scan_price = price
            self._last_result = res

        sig_label = res["signal"]
        score = res["score"]
        market = res["market"]
        matches = res["matches"]
        pa_hits = res.get("pricePatterns") or []
        pa_names = ", ".join(h["name"] for h in pa_hits[:2]) if pa_hits else "Structure"

        side = "BUY" if "BUY" in sig_label else ("SELL" if "SELL" in sig_label else "NEUTRAL")
        reason = f"[{market}] {sig_label} ({score}%) | Matches:{matches} | {pa_names}"

        diag = {
            "signal": sig_label,
            "score": score,
            "market": market,
            "matches": matches,
            "reason": reason,
            "side": side,
            "pricePatterns": pa_hits,
        }

        if (
            sig_label in ("BUY", "SELL")
            and (epoch_ts - self.last_signal_ts) >= self.cooldown_seconds
            and candle_id != self.last_signal_candle_id
        ):
            self.last_signal_ts = epoch_ts
            self.last_signal_candle_id = candle_id
            top_pat = pa_hits[0]["name"].upper().replace(" ", "_") if pa_hits else market.upper()
            sig = B7PROSignal(
                pair=self.pair,
                candle_id=candle_id,
                direction=sig_label,
                duration_seconds=60,
                timeframe_label="M1",
                confidence=score,
                pattern=f"B7PRO_{top_pat}",
                reason=reason,
                market=market,
            )
            return sig, diag

        return None, diag

    def reset_cooldown(self) -> None:
        self.last_signal_ts = 0.0
        self.last_signal_candle_id = None


class B7PROScannerManager:
    """Thread-friendly manager holding per-pair B7PROScanner buffers."""

    def __init__(self, cooldown_seconds: float = 45.0, max_candles: int = 240):
        self.cooldown_seconds = cooldown_seconds
        self.max_candles = max_candles
        self._pairs: Dict[str, _PairScannerState] = {}

    def _get(self, pair: str) -> _PairScannerState:
        st = self._pairs.get(pair)
        if st is None:
            st = _PairScannerState(
                pair=pair,
                cooldown_seconds=self.cooldown_seconds,
                max_candles=self.max_candles,
            )
            self._pairs[pair] = st
        return st

    def warmup_tick(self, pair: str, price: float, sec: float, candle_id: int) -> None:
        """Update candle buffer without running full historical scan."""
        self._get(pair).update_tick(price=price, sec=sec, candle_id=candle_id)

    def tick(
        self,
        pair: str,
        price: float,
        sec: float,
        candle_id: int,
        epoch_ts: Optional[float] = None,
    ) -> Tuple[Optional[B7PROSignal], dict]:
        if epoch_ts is None:
            epoch_ts = time.time()
        st = self._get(pair)
        st.update_tick(price=price, sec=sec, candle_id=candle_id)
        return st.evaluate(price=price, sec=sec, candle_id=candle_id, epoch_ts=epoch_ts)

    def reset(self) -> None:
        for st in self._pairs.values():
            st.reset_cooldown()

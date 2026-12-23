"""B7PRO_FRACTAL - Rei do Fractal Pro + Donchian(11) / EMA(11) Signal Engine (M1).

Pure-Python (zero external deps, Chaquopy-ready) port of B7PRO_FRACTAL.mq4:
  - BUY  : c0 > c1 and c1 > o2 and c3 > c2
  - SELL : c0 < c1 and c1 < o2 and c3 < c2
  - Context: Donchian(11) upper/lower & EMA(11) micro-trend
  - Anti-duplicate: fires at most once per M1 candle_id + cooldown guard
"""
from collections import deque
from dataclasses import dataclass
import time
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class B7PROFractalSignal:
    pair: str
    candle_id: int
    direction: str          # "BUY" | "SELL"
    duration_seconds: int   # 60 (1m)
    timeframe_label: str    # "M1"
    confidence: int         # 0..100
    pattern: str
    reason: str


@dataclass
class _FractalCandle:
    candle_id: int
    open: float
    high: float
    low: float
    close: float
    ticks: int = 1


def _ema_last(values: List[float], period: int) -> Optional[float]:
    if not values:
        return None
    k = 2.0 / (period + 1.0)
    ema_val = values[0]
    for v in values[1:]:
        ema_val = v * k + ema_val * (1.0 - k)
    return ema_val


class _PairFractalState:
    """Per-pair M1 candle builder and B7PRO_FRACTAL evaluator."""

    MIN_CANDLES = 12  # 4 bars (c0..c3) + Donchian(11) / EMA(11)

    def __init__(
        self,
        pair: str,
        donchian_period: int = 11,
        ema_period: int = 11,
        cooldown_seconds: float = 45.0,
        max_candles: int = 200,
    ):
        self.pair = pair
        self.donchian_period = max(4, int(donchian_period))
        self.ema_period = max(2, int(ema_period))
        self.cooldown_seconds = float(cooldown_seconds)
        self.candles: deque = deque(maxlen=max_candles)
        self.current: Optional[_FractalCandle] = None
        self.last_signal_ts: float = 0.0
        self.last_signal_candle_id: Optional[int] = None
        self.seeded: bool = False

    def seed_candles(self, candle_dicts: List[dict]) -> int:
        """Seed historical closed M1 candles from broker/feed so warm-up is instant."""
        if not candle_dicts:
            return len(self.candles)
        by_cid: Dict[int, _FractalCandle] = {}
        for c in list(self.candles):
            by_cid[c.candle_id] = c
        for item in candle_dicts:
            try:
                ts = float(item.get("created_at") or item.get("time") or item.get("timestamp") or 0)
                if ts > 1e12:
                    ts /= 1000.0
                if ts <= 0:
                    continue
                cid = int(ts // 60) * 60
                o = float(item.get("open") or item.get("close") or 0)
                h = float(item.get("high") or o)
                l = float(item.get("low") or o)
                cl = float(item.get("close") or o)
                if cl <= 0:
                    continue
                by_cid[cid] = _FractalCandle(cid, o, max(o, h, cl), min(o, l, cl), cl, 10)
            except Exception:
                continue

        if not by_cid:
            return len(self.candles)

        now_cid = int(time.time() // 60) * 60
        self.candles.clear()
        for cid in sorted(by_cid.keys()):
            if cid < now_cid:
                self.candles.append(by_cid[cid])
            elif cid == now_cid and self.current is None:
                self.current = by_cid[cid]
        self.seeded = True
        return len(self.candles)

    def update_tick(self, price: float, candle_id: int) -> None:
        if self.current is None:
            self.current = _FractalCandle(candle_id, price, price, price, price, 1)
            return
        if candle_id > self.current.candle_id:
            self.candles.append(self.current)
            self.current = _FractalCandle(candle_id, price, price, price, price, 1)
        elif candle_id == self.current.candle_id:
            c = self.current
            if price > c.high:
                c.high = price
            if price < c.low:
                c.low = price
            c.close = price
            c.ticks += 1

    def _all_candles(self) -> List[_FractalCandle]:
        out = list(self.candles)
        if self.current is not None:
            out.append(self.current)
        return out

    def evaluate(self, price: float, candle_id: int, epoch_ts: float) -> Tuple[Optional[B7PROFractalSignal], dict]:
        all_c = self._all_candles()
        count = len(all_c)
        if count < self.MIN_CANDLES:
            diag = {
                "signal": "HOLD",
                "reason": f"B7PRO_FRACTAL WARM-UP M1 ({count}/{self.MIN_CANDLES})",
                "side": "NEUTRAL",
                "candles": count,
            }
            return None, diag

        # i=0 (current), i+1 (1 bar ago), i+2 (2 bars ago), i+3 (3 bars ago)
        bar0 = all_c[-1]
        bar1 = all_c[-2]
        bar2 = all_c[-3]
        bar3 = all_c[-4]

        c0 = bar0.close
        c1 = bar1.close
        c2 = bar2.close
        c3 = bar3.close
        o2 = bar2.open

        don_win = all_c[-self.donchian_period:]
        upper = max(c.high for c in don_win)
        lower = min(c.low for c in don_win)
        ema_micro = _ema_last([c.close for c in all_c], self.ema_period) or c0

        # Toleransi micro-flat (penting untuk Z-CRY/IDX) sambil menjaga momentum arah bersih
        is_buy = (c0 > c1) and (c1 >= o2) and (c3 >= c2) and (c0 > c2) and ((c1 > o2) or (c3 > c2))
        is_sell = (c0 < c1) and (c1 <= o2) and (c3 <= c2) and (c0 < c2) and ((c1 < o2) or (c3 < c2))

        direction: Optional[str] = None
        if is_buy and not is_sell:
            direction = "BUY"
        elif is_sell and not is_buy:
            direction = "SELL"

        trend_lbl = "UP" if c0 >= ema_micro else "DOWN"
        pattern = f"FRACTAL_{direction}" if direction else "HOLD"
        don_fmt = ".6f" if (upper - lower) < 0.05 else ".4f"
        reason = f"[FRACTAL] {pattern} | EMA11:{trend_lbl} | Donchian[{lower:{don_fmt}}-{upper:{don_fmt}}]"
        side = direction if direction else ("BUY" if c0 > ema_micro else ("SELL" if c0 < ema_micro else "NEUTRAL"))

        diag = {
            "signal": direction or "HOLD",
            "reason": reason,
            "side": side,
            "candles": count,
            "upper": upper,
            "lower": lower,
            "ema11": ema_micro,
        }

        if (
            direction is not None
            and candle_id != self.last_signal_candle_id
            and (epoch_ts - self.last_signal_ts) >= self.cooldown_seconds
        ):
            self.last_signal_ts = epoch_ts
            self.last_signal_candle_id = candle_id
            # Confidence boost if aligned with micro EMA(11)
            aligned = (direction == "BUY" and c0 >= ema_micro) or (direction == "SELL" and c0 <= ema_micro)
            conf = 84 if aligned else 78
            sig = B7PROFractalSignal(
                pair=self.pair,
                candle_id=candle_id,
                direction=direction,
                duration_seconds=60,
                timeframe_label="M1",
                confidence=conf,
                pattern="B7PRO_FRACTAL",
                reason=reason,
            )
            return sig, diag

        return None, diag

    def reset_cooldown(self) -> None:
        self.last_signal_ts = 0.0
        self.last_signal_candle_id = None


class B7PROFractalManager:
    """Thread-friendly manager holding per-pair B7PRO_FRACTAL state."""

    def __init__(self, donchian_period: int = 11, ema_period: int = 11, cooldown_seconds: float = 45.0):
        self.donchian_period = donchian_period
        self.ema_period = ema_period
        self.cooldown_seconds = cooldown_seconds
        self._pairs: Dict[str, _PairFractalState] = {}

    def _get(self, pair: str) -> _PairFractalState:
        st = self._pairs.get(pair)
        if st is None:
            st = _PairFractalState(
                pair=pair,
                donchian_period=self.donchian_period,
                ema_period=self.ema_period,
                cooldown_seconds=self.cooldown_seconds,
            )
            self._pairs[pair] = st
        return st

    def is_seeded(self, pair: str) -> bool:
        st = self._pairs.get(pair)
        return bool(st and st.seeded)

    def seed_candles(self, pair: str, candle_dicts: List[dict]) -> int:
        return self._get(pair).seed_candles(candle_dicts)

    def warmup_tick(self, pair: str, price: float, candle_id: int) -> None:
        self._get(pair).update_tick(price=price, candle_id=candle_id)

    def tick(
        self,
        pair: str,
        price: float,
        candle_id: int,
        epoch_ts: Optional[float] = None,
    ) -> Tuple[Optional[B7PROFractalSignal], dict]:
        if epoch_ts is None:
            epoch_ts = time.time()
        st = self._get(pair)
        st.update_tick(price=price, candle_id=candle_id)
        return st.evaluate(price=price, candle_id=candle_id, epoch_ts=epoch_ts)

    def reset(self, pair: Optional[str] = None) -> None:
        if pair is None:
            for st in self._pairs.values():
                st.reset_cooldown()
        else:
            st = self._pairs.get(pair)
            if st is not None:
                st.reset_cooldown()

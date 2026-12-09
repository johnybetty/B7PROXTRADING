"""B7PRO_C5 - 5-Candle Cycle (C1-C5) Signal Engine with End-of-C4 Trigger (sec >= 57s).

Pure-Python (zero external deps, Chaquopy-ready) wrapper around C5SignalEngine.
"""
from collections import deque
from dataclasses import dataclass
import json
import math
import time
from typing import Dict, List, Optional, Tuple


class C5SignalEngine:
    def __init__(
        self,
        alinhamento_min1=True,   # True: C1 di menit 1 (C5 di menit 0 & 5), False: C1 di menit 0 (C5 di menit 4 & 9)
        ciclo_n=5,               # Jumlah candle per siklus (default 5)
        modo="MAJ_FAV",          # MAJ_FAV, MAJ_CON, REP_ULT, INV_ULT, UNA_FAV, UNA_CON, MAJ3_FAV, MAJ3_CON
        doji_anula=True,         # True: Doji membatalkan siklus, False: Doji diabaikan
        usar_paradas=True,       # Aktifkan filter pasar datar (par travado)
        paradas_max=8.0,         # Maksimal persentase candle stagnan (%)
        paradas_janela=200       # Jendela evaluasi candle stagnan
    ):
        self.alinhamento_min1 = alinhamento_min1
        self.ciclo_n = max(2, min(20, int(ciclo_n)))
        self.modo = modo
        self.doji_anula = doji_anula
        self.usar_paradas = usar_paradas
        self.paradas_max = float(paradas_max)
        self.paradas_janela = int(paradas_janela)

    def _is_valid_num(self, x):
        return x is not None and not math.isnan(float(x))

    def _get_direction(self, o, c):
        if not (self._is_valid_num(o) and self._is_valid_num(c)):
            return None
        if c > o:
            return 1    # Bullish
        elif c < o:
            return -1   # Bearish
        return 0        # Doji

    def _check_par_travado(self, closes):
        if not self.usar_paradas or len(closes) < 2:
            return False, 0.0

        limit = min(self.paradas_janela, len(closes) - 1)
        paradas = 0
        vistas = 0
        for i in range(1, limit + 1):
            a1 = closes[-i]
            b1 = closes[-i - 1]
            if not (self._is_valid_num(a1) and self._is_valid_num(b1)):
                break
            vistas += 1
            if a1 == b1:
                paradas += 1

        if vistas == 0:
            return False, 0.0

        pc_paradas = (paradas / vistas) * 100.0
        return (pc_paradas > self.paradas_max), pc_paradas

    def analyze_json(self, candles_json, timeframe_sec=60):
        """Entry point untuk dipanggil dari Kotlin menggunakan string JSON."""
        candles = json.loads(candles_json)
        return json.dumps(self.analyze(candles, timeframe_sec))

    def analyze(self, candles, timeframe_sec=60):
        """
        Menganalisis array candles dan mengembalikan sinyal murni: 'BUY', 'SELL', atau None.
        """
        if not candles or len(candles) < max(self.ciclo_n, 2):
            return {"signal": None, "reason": "Data historis kurang"}

        curr_candle = candles[-1]
        curr_ts = curr_candle.get("timestamp")
        if not self._is_valid_num(curr_ts) or timeframe_sec <= 0:
            return {"signal": None, "reason": "Timestamp tidak valid"}

        # 1. Penyelarasan posisi siklus berbasis timestamp
        desloc = 1 if self.alinhamento_min1 else 0
        m = math.floor(curr_ts / timeframe_sec)
        pos_atual = (m - desloc) % self.ciclo_n
        pos_ordem = (m + 1 - desloc) % self.ciclo_n
        ultima = self.ciclo_n - 1
        eh_c5 = (pos_ordem == ultima)

        if not eh_c5:
            return {
                "signal": None,
                "position": f"C{pos_atual + 1}/{self.ciclo_n}",
                "reason": "Menunggu penutupan C4"
            }

        # 2. Pembacaan arah C1..C(n-1)
        n_ler = self.ciclo_n - 1
        recent = candles[-n_ler:]
        dirs = [self._get_direction(c.get("open"), c.get("close")) for c in recent]

        if None in dirs:
            return {"signal": None, "reason": "Data OHLC tidak lengkap"}

        lado = 0
        if self.modo in ("MAJ_FAV", "MAJ_CON"):
            if not (self.doji_anula and 0 in dirs):
                s = sum(dirs)
                if s != 0:
                    v = 1 if s > 0 else -1
                    lado = v if self.modo == "MAJ_FAV" else -v

        elif self.modo in ("REP_ULT", "INV_ULT"):
            v = dirs[-1]  # Candle C4
            if v != 0:
                lado = v if self.modo == "REP_ULT" else -v

        elif self.modo in ("UNA_FAV", "UNA_CON"):
            if 0 not in dirs and len(set(dirs)) == 1:
                v = dirs[0]
                lado = v if self.modo == "UNA_FAV" else -v

        elif self.modo in ("MAJ3_FAV", "MAJ3_CON") and n_ler >= 2:
            sub_dirs = dirs[:-1]  # C1..C3 (abaikan C4)
            if not (self.doji_anula and 0 in sub_dirs):
                s = sum(sub_dirs)
                if s != 0:
                    v = 1 if s > 0 else -1
                    lado = v if self.modo == "MAJ3_FAV" else -v

        signal = "BUY" if lado == 1 else ("SELL" if lado == -1 else None)

        # 3. Filter Pasar Datar (Par Travado)
        closes = [c.get("close") for c in candles]
        par_travado, pc_paradas = self._check_par_travado(closes)
        if par_travado:
            signal = None

        mapa_str = "".join("S" if v == 1 else ("D" if v == -1 else "-") for v in dirs)

        return {
            "signal": signal,                 # "BUY", "SELL", atau None
            "position": f"C{pos_atual + 1}/{self.ciclo_n}",
            "cycle_map": mapa_str,
            "stagnant_pct": round(pc_paradas, 1),
            "reason": "Pasar datar (par travado)" if par_travado else ("Sinyal valid" if signal else "Tidak ada pola")
        }


@dataclass(frozen=True)
class B7PROC5Signal:
    pair: str
    candle_id: int
    direction: str          # "BUY" | "SELL"
    duration_seconds: int   # 60
    timeframe_label: str    # "M1"
    confidence: int         # 80
    pattern: str
    reason: str


class _PairC5State:
    """Per-pair M1 candle buffer and end-of-C4 trigger state."""

    TRIGGER_SECOND = 57.0

    def __init__(self, pair: str, engine: C5SignalEngine, cooldown_seconds: float = 45.0, max_candles: int = 240):
        self.pair = pair
        self.engine = engine
        self.cooldown_seconds = cooldown_seconds
        self.candles: deque = deque(maxlen=max_candles)
        self.current_candle_id: Optional[int] = None
        self.last_signal_ts: float = 0.0
        self.last_signal_candle_id: Optional[int] = None

    def update_tick(self, price: float, candle_id: int) -> None:
        cid = int(candle_id)
        if self.current_candle_id is None or cid > self.current_candle_id:
            self.current_candle_id = cid
            self.candles.append({
                "timestamp": cid,
                "open": float(price),
                "high": float(price),
                "low": float(price),
                "close": float(price),
            })
        elif cid == self.current_candle_id and self.candles:
            c = self.candles[-1]
            p = float(price)
            if p > c["high"]:
                c["high"] = p
            if p < c["low"]:
                c["low"] = p
            c["close"] = p

    def evaluate(
        self,
        sec: float,
        candle_id: int,
        epoch_ts: float,
    ) -> Tuple[Optional[B7PROC5Signal], dict]:
        count = len(self.candles)
        if count < self.engine.ciclo_n:
            diag = {
                "reason": f"B7PRO_C5 WARM-UP ({count}/{self.engine.ciclo_n} candle)",
                "side": "NEUTRAL",
            }
            return None, diag

        res = self.engine.analyze(list(self.candles), timeframe_sec=60)
        pos = res.get("position", "")
        cmap = res.get("cycle_map", "")
        stag = res.get("stagnant_pct", 0.0)
        sig_dir = res.get("signal")
        base_reason = res.get("reason", "Observing")

        if sig_dir in ("BUY", "SELL"):
            if sec < self.TRIGGER_SECOND:
                diag = {
                    "reason": f"[{pos}] PRE-{sig_dir} ({cmap}) | Tunggu akhir C4 (>={int(self.TRIGGER_SECOND)}s, skrg {sec:.1f}s)",
                    "side": sig_dir,
                }
                return None, diag

            diag = {
                "reason": f"[{pos}] {sig_dir} ({cmap}) | Stagnan:{stag}% | {base_reason}",
                "side": sig_dir,
            }

            if (
                (epoch_ts - self.last_signal_ts) >= self.cooldown_seconds
                and candle_id != self.last_signal_candle_id
            ):
                self.last_signal_ts = epoch_ts
                self.last_signal_candle_id = candle_id
                sig = B7PROC5Signal(
                    pair=self.pair,
                    candle_id=candle_id,
                    direction=sig_dir,
                    duration_seconds=60,
                    timeframe_label="M1",
                    confidence=80,
                    pattern=f"B7PRO_C5_{cmap or self.engine.modo}",
                    reason=diag["reason"],
                )
                return sig, diag

            return None, diag

        diag = {
            "reason": f"[{pos or 'C5'}] {base_reason}" + (f" ({cmap})" if cmap else ""),
            "side": "NEUTRAL",
        }
        return None, diag

    def reset_cooldown(self) -> None:
        self.last_signal_ts = 0.0
        self.last_signal_candle_id = None


class B7PROC5Manager:
    """Thread-friendly manager holding per-pair B7PRO_C5 state."""

    def __init__(self, cooldown_seconds: float = 45.0, max_candles: int = 240):
        self.cooldown_seconds = cooldown_seconds
        self.max_candles = max_candles
        self.engine = C5SignalEngine()
        self._pairs: Dict[str, _PairC5State] = {}

    def _get(self, pair: str) -> _PairC5State:
        st = self._pairs.get(pair)
        if st is None:
            st = _PairC5State(
                pair=pair,
                engine=self.engine,
                cooldown_seconds=self.cooldown_seconds,
                max_candles=self.max_candles,
            )
            self._pairs[pair] = st
        return st

    def warmup_tick(self, pair: str, price: float, candle_id: int) -> None:
        self._get(pair).update_tick(price=price, candle_id=candle_id)

    def tick(
        self,
        pair: str,
        price: float,
        sec: float,
        candle_id: int,
        epoch_ts: Optional[float] = None,
    ) -> Tuple[Optional[B7PROC5Signal], dict]:
        if epoch_ts is None:
            epoch_ts = time.time()
        st = self._get(pair)
        st.update_tick(price=price, candle_id=candle_id)
        return st.evaluate(sec=sec, candle_id=candle_id, epoch_ts=epoch_ts)

    def reset(self) -> None:
        for st in self._pairs.values():
            st.reset_cooldown()

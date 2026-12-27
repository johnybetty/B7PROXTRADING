"""analyze_signals_csv.py — Evaluator Performa Sinyal & Order untuk signals_live.csv.

Membaca log `signals_live.csv` dari BPRO7X_app dan menghitung statistik objektif:
  - Total order, WIN / LOSE / DRAW, Winrate %, Net Profit, Profit Factor
  - Max Losing Streak & Max Drawdown (berdasarkan urutan kronologis baris order)
  - Rata-rata payout ratio & Break-even Winrate (1 / (1 + payout))
  - Breakdown per pattern, per durasi Blitz (5s / 15s / 30s), per arah (BUY / SELL), dan per pair

Pemakaian:
  python analyze_signals_csv.py
  python analyze_signals_csv.py --csv signals_live.csv --pattern B7PRO_DSECONDS
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from dataclasses import dataclass, field
import re
from typing import Dict, Iterable, List, Optional


PAIR_RE = re.compile(r"\[([^\]]+)\]")
DUR_RE = re.compile(r"_([0-9]+S)(?:_|$)", re.IGNORECASE)


@dataclass
class Stats:
    wins: int = 0
    losses: int = 0
    draws: int = 0
    profit: float = 0.0
    gross_win: float = 0.0
    gross_loss: float = 0.0
    win_payouts: List[float] = field(default_factory=list)
    peak_eq: float = 0.0
    eq: float = 0.0
    max_dd: float = 0.0
    cur_lose_streak: int = 0
    max_lose_streak: int = 0

    def add(self, result: str, amount: float, profit: float) -> None:
        r = result.strip().upper()
        if r == "WIN":
            self.wins += 1
            self.gross_win += max(0.0, profit)
            if amount > 0 and profit > 0:
                self.win_payouts.append(profit / amount)
            self.cur_lose_streak = 0
        elif r == "LOSE":
            self.losses += 1
            self.gross_loss += abs(profit) if profit < 0 else max(0.0, amount)
            self.cur_lose_streak += 1
            if self.cur_lose_streak > self.max_lose_streak:
                self.max_lose_streak = self.cur_lose_streak
        elif r in ("DRAW", "TIE", "EQUAL"):
            self.draws += 1
        else:
            return

        self.profit += profit
        self.eq += profit
        if self.eq > self.peak_eq:
            self.peak_eq = self.eq
        dd = self.peak_eq - self.eq
        if dd > self.max_dd:
            self.max_dd = dd

    @property
    def decided(self) -> int:
        return self.wins + self.losses

    @property
    def total(self) -> int:
        return self.wins + self.losses + self.draws

    @property
    def winrate_pct(self) -> float:
        return (self.wins / self.decided * 100.0) if self.decided > 0 else 0.0

    @property
    def avg_payout(self) -> float:
        return (sum(self.win_payouts) / len(self.win_payouts)) if self.win_payouts else 0.0

    @property
    def breakeven_pct(self) -> Optional[float]:
        p = self.avg_payout
        if p <= 0.0:
            return None
        return (1.0 / (1.0 + p)) * 100.0

    @property
    def profit_factor(self) -> float:
        if self.gross_loss == 0.0:
            return float("inf") if self.gross_win > 0 else 0.0
        return self.gross_win / self.gross_loss


def _parse_float(val: str) -> float:
    try:
        return float((val or "").strip())
    except ValueError:
        return 0.0


def _extract_pair(mode: str) -> str:
    m = PAIR_RE.search(mode or "")
    return m.group(1).strip() if m else (mode or "UNKNOWN").strip()


def _extract_duration(pattern: str) -> str:
    m = DUR_RE.search(pattern or "")
    return m.group(1).lower() if m else "-"


def _print_table(title: str, groups: Dict[str, Stats], min_trades: int = 1) -> None:
    rows = [(k, s) for k, s in groups.items() if s.total >= min_trades]
    rows.sort(key=lambda kv: (-kv[1].total, -kv[1].winrate_pct, kv[0]))
    print(f"\n=== {title} ===")
    if not rows:
        print("  (tidak ada data)")
        return
    print(f"  {'Kategori':<34} {'N':>5} {'W/L/D':>10} {'WR%':>7} {'BE%':>7} {'PF':>6} {'MaxLS':>5} {'Net Profit':>14}")
    print("  " + "-" * 94)
    for name, s in rows:
        wld = f"{s.wins}/{s.losses}/{s.draws}"
        be = f"{s.breakeven_pct:.1f}%" if s.breakeven_pct is not None else "  -"
        pf = f"{s.profit_factor:.2f}" if s.profit_factor != float("inf") else " inf"
        label = name if len(name) <= 34 else name[:31] + "..."
        print(
            f"  {label:<34} {s.total:>5} {wld:>10} {s.winrate_pct:>6.1f}% {be:>7} "
            f"{pf:>6} {s.max_lose_streak:>5} {s.profit:>14,.1f}"
        )


def analyze_csv(csv_path: str, pattern_filter: Optional[str] = None, min_trades: int = 1) -> int:
    overall = Stats()
    by_pattern: Dict[str, Stats] = defaultdict(Stats)
    by_duration: Dict[str, Stats] = defaultdict(Stats)
    by_direction: Dict[str, Stats] = defaultdict(Stats)
    by_pair: Dict[str, Stats] = defaultdict(Stats)
    total_signals = 0
    matched_signals = 0

    with open(csv_path, "r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        for row in reader:
            total_signals += 1
            pattern = (row.get("pattern") or "UNKNOWN").strip()
            if pattern_filter and pattern_filter.upper() not in pattern.upper():
                continue
            matched_signals += 1

            placed = (row.get("order_placed") or "").strip().upper()
            result = (row.get("order_result") or "").strip().upper()
            if placed != "YES" or result not in ("WIN", "LOSE", "DRAW", "TIE", "EQUAL"):
                continue

            amount = _parse_float(row.get("order_amount") or "0")
            profit = _parse_float(row.get("profit") or "0")
            direction = (row.get("direction") or "UNKNOWN").strip().upper()
            pair = _extract_pair(row.get("mode") or "")
            duration = _extract_duration(pattern)

            overall.add(result, amount, profit)
            by_pattern[pattern].add(result, amount, profit)
            by_duration[duration].add(result, amount, profit)
            by_direction[direction].add(result, amount, profit)
            by_pair[pair].add(result, amount, profit)

    print(f"File: {csv_path}")
    print(f"Total baris sinyal: {total_signals} | Cocok filter: {matched_signals} | Order selesai: {overall.total}")
    if overall.total == 0:
        print("Belum ada order selesai (WIN/LOSE/DRAW) yang cocok dengan filter.")
        return 0

    be_txt = f"{overall.breakeven_pct:.2f}%" if overall.breakeven_pct is not None else "N/A"
    pf_txt = f"{overall.profit_factor:.2f}" if overall.profit_factor != float("inf") else "inf"
    print(
        f"Ringkasan: W={overall.wins} L={overall.losses} D={overall.draws} | "
        f"WR={overall.winrate_pct:.2f}% | Avg Payout={overall.avg_payout*100:.1f}% | Break-even={be_txt} | "
        f"PF={pf_txt} | MaxLS={overall.max_lose_streak} | MaxDD={overall.max_dd:,.1f} | Net={overall.profit:,.1f}"
    )

    _print_table("Per Pattern", by_pattern, min_trades=min_trades)
    _print_table("Per Durasi (dari nama pattern)", by_duration, min_trades=min_trades)
    _print_table("Per Arah", by_direction, min_trades=min_trades)
    _print_table("Per Mode/Pair", by_pair, min_trades=min_trades)
    return 0


def main(argv: Optional[Iterable[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Analisa performa order dari signals_live.csv")
    parser.add_argument("--csv", default="signals_live.csv", help="Path file CSV log sinyal")
    parser.add_argument("--pattern", default=None, help="Filter substring pattern (mis. B7PRO_DSECONDS)")
    parser.add_argument("--min-trades", type=int, default=1, help="Minimum order per grup agar ditampilkan")
    args = parser.parse_args(list(argv) if argv is not None else None)
    return analyze_csv(args.csv, pattern_filter=args.pattern, min_trades=max(1, args.min_trades))


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Raw directional edge test.

Strips away stops, targets, position sizing and fees, and asks the only
question that matters first: after the strategy fires, does price actually
move in the signalled direction?

For every signal it records the signed forward return of the underlying over
several horizons, and compares that against the unconditional return of a
random bar in the same sessions (the null). A strategy with an edge must beat
its own null by a margin large enough to pay for costs.

If the signal has no raw edge, no stop/target/fee tuning can make the system
profitable, and the entry logic has to be replaced rather than re-parameterised.
"""

import statistics
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from replay_harness import (  # noqa: E402
    DATA_DIR, SYMBOL_FILES, BENCHMARK_FILE, WARMUP_BARS,
    base_config, load_bars, to_dict, bar_time,
)
from strategy_engine import StrategyEngine  # noqa: E402

HORIZONS = [1, 3, 6, 12, 24]  # in 5m bars: 5m, 15m, 30m, 1h, 2h


def signed_fwd(bars, i, h, side):
    """Signed % return from close[i] to close[i+h], clipped to the session."""
    j = min(i + h, len(bars) - 1)
    if j <= i:
        return None
    entry, exit_ = bars[i][4], bars[j][4]
    if entry <= 0:
        return None
    r = (exit_ - entry) / entry * 100.0
    return r if side == "BUY" else -r


def main():
    cfg = base_config({})
    engine = StrategyEngine(cfg)

    per_symbol = {s: load_bars(DATA_DIR / f) for s, f in SYMBOL_FILES.items()
                  if (DATA_DIR / f).exists()}
    bench = load_bars(DATA_DIR / BENCHMARK_FILE)
    days = sorted(set().union(*[set(d.keys()) for d in per_symbol.values()]))

    sig_returns = {h: [] for h in HORIZONS}
    null_returns = {h: [] for h in HORIZONS}
    by_symbol = defaultdict(lambda: {h: [] for h in HORIZONS})
    n_signals = 0
    n_bars_scanned = 0

    for day in days:
        bench_today = bench.get(day, [])
        bench_hist = []
        for prev in reversed([d for d in days if d < day]):
            bench_hist = bench.get(prev, []) + bench_hist
            if len(bench_hist) >= WARMUP_BARS:
                break
        bench_hist = bench_hist[-WARMUP_BARS:]

        for sym, by_day in per_symbol.items():
            today = by_day.get(day)
            if not today:
                continue
            hist = []
            for prev in reversed([d for d in days if d < day]):
                hist = by_day.get(prev, []) + hist
                if len(hist) >= WARMUP_BARS:
                    break
            hist = hist[-WARMUP_BARS:]

            for i in range(len(today)):
                tstr = bar_time(today[i])
                if not (cfg["no_entries_before"] <= tstr < cfg["no_entries_after"]):
                    continue
                window = hist + today[: i + 1]
                if len(window) < 40:
                    continue
                n_bars_scanned += 1

                # Null distribution: unconditional LONG return from this same bar.
                for h in HORIZONS:
                    r = signed_fwd(today, i, h, "BUY")
                    if r is not None:
                        null_returns[h].append(r)

                bw = to_dict(bench_hist + bench_today[: i + 1]) if bench_today else None
                sig = engine.evaluate(sym, to_dict(window), exchange="NSE",
                                      benchmark_bars=bw)
                if not isinstance(sig, dict):
                    continue
                if sig.get("direction") not in ("LONG", "SHORT"):
                    continue

                n_signals += 1
                side = "BUY" if sig["direction"] == "LONG" else "SELL"
                for h in HORIZONS:
                    r = signed_fwd(today, i, h, side)
                    if r is not None:
                        sig_returns[h].append(r)
                        by_symbol[sym][h].append(r)

    print(f"sessions         {len(days)}  ({days[0]} .. {days[-1]})")
    print(f"bars evaluated   {n_bars_scanned}")
    print(f"signals fired    {n_signals}  "
          f"({100*n_signals/max(1,n_bars_scanned):.1f}% of eligible bars)")
    print()
    print("Signed forward return after a signal, vs the unconditional null")
    print(f"{'horizon':>8s} {'n':>6s} {'mean%':>8s} {'median%':>8s} "
          f"{'hit>0%':>7s} | {'null mean%':>10s} {'null hit%':>9s} "
          f"| {'edge (bps)':>10s} {'t-stat':>7s}")
    print("-" * 98)
    for h in HORIZONS:
        s = sig_returns[h]
        nl = null_returns[h]
        if not s or not nl:
            continue
        sm, nm = statistics.mean(s), statistics.mean(nl)
        hit = 100 * len([x for x in s if x > 0]) / len(s)
        nhit = 100 * len([x for x in nl if x > 0]) / len(nl)
        sd = statistics.pstdev(s) or 1e-9
        t = (sm - nm) / (sd / (len(s) ** 0.5))
        print(f"{h*5:6d}m {len(s):6d} {sm:8.4f} {statistics.median(s):8.4f} "
              f"{hit:7.1f} | {nm:10.4f} {nhit:9.1f} | "
              f"{(sm-nm)*100:10.2f} {t:7.2f}")

    print()
    print("Per-symbol mean signed forward return at 30m (6 bars):")
    for sym in sorted(by_symbol):
        v = by_symbol[sym][6]
        if v:
            print(f"  {sym:12s} n={len(v):5d} mean={statistics.mean(v):+8.4f}% "
                  f"hit={100*len([x for x in v if x>0])/len(v):5.1f}%")

    print()
    rt_cost_pct = 0.111  # measured median round-trip cost, % of notional
    print(f"Round-trip cost to beat: {rt_cost_pct:.3f}% of notional")
    for h in HORIZONS:
        s = sig_returns[h]
        if s:
            print(f"  {h*5:3d}m mean gross {statistics.mean(s):+.4f}%  "
                  f"-> net after cost {statistics.mean(s)-rt_cost_pct:+.4f}%")


if __name__ == "__main__":
    main()

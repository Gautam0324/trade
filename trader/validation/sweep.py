#!/usr/bin/env python3
"""
Hypothesis sweep over the replay harness.

Loads the archived bars once, then replays a small set of PRINCIPLED variants.
This is deliberately not a grid search: every variant answers a specific
question about a defect found in the audit, so the result can be reasoned
about instead of curve-fitted.
"""

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from replay_harness import (  # noqa: E402
    DATA_DIR, SYMBOL_FILES, BENCHMARK_FILE, Replay, base_config,
    load_bars, metrics,
)

VARIANTS = [
    # label, overrides, question answered
    ("A baseline 0.70%SL 1.5R conf>=2",
     {}, "current live config after today's commit"),

    ("B confluence needs 3 families",
     {"min_confluence_families": 3},
     "does requiring a third independent family help?"),

    # 3 families already scores 85, so a threshold of 85 is not stricter than B.
    # 105 forces three families AND regime alignment (85 + 20).
    ("C 3 families AND regime aligned",
     {"min_confluence_families": 3, "min_confluence_score": 105.0},
     "stricter still: three families AND a matching regime"),

    ("D SL 1.2% 1.5R",
     {"min_sl_pct": 0.012}, "is the stop inside noise?"),

    ("E SL 0.70% 2.5R",
     {"min_sl_pct": 0.0070, "reward_risk": 2.5},
     "fix payoff by widening target"),

    ("F SL 0.70% 1.0R",
     {"min_sl_pct": 0.0070, "reward_risk": 1.0},
     "or by shrinking it so it is reachable intraday"),

    ("G entries stop 12:30",
     {"no_entries_after": "12:30"},
     "do late entries just die at EOD?"),

    ("H SL 1.2% 2.0R conf>=3",
     {"min_sl_pct": 0.012, "reward_risk": 2.0,
      "min_confluence_families": 3}, "combined"),

    ("I SL 1.2% 2.0R conf>=3 stop 12:30",
     {"min_sl_pct": 0.012, "reward_risk": 2.0,
      "min_confluence_families": 3,
      "no_entries_after": "12:30"}, "combined + time filter"),

    ("J cooldown 12 bars conf>=3",
     {"min_confluence_families": 3, "cooldown_bars": 12},
     "does per-symbol churn matter?"),
]


def main():
    print("loading archived bars ...")
    per_symbol = {s: load_bars(DATA_DIR / f) for s, f in SYMBOL_FILES.items()
                  if (DATA_DIR / f).exists()}
    bench = load_bars(DATA_DIR / BENCHMARK_FILE)
    days = sorted(set().union(*[set(d.keys()) for d in per_symbol.values()]))
    print(f"  {len(per_symbol)} symbols, {len(days)} sessions "
          f"({days[0]} .. {days[-1]})\n")

    hdr = (f"{'variant':34s} {'n':>4s} {'net':>10s} {'gross':>9s} {'fees':>8s} "
           f"{'WR%':>6s} {'payoff':>6s} {'exp':>8s} {'EOD%':>5s} {'W/L days':>9s}")
    print(hdr)
    print("-" * len(hdr))

    rows = []
    for label, ov, _q in VARIANTS:
        cfg = base_config(ov)
        rep = Replay(cfg)
        rep.run(per_symbol, bench, days)
        m = metrics(rep.trades, rep.daily, cfg["budget"], label)
        if not m.get("n"):
            print(f"{label:34s} {'0':>4s}  (no trades)")
            rows.append((label, m, None))
            continue
        eod = m["by_reason"].get("EOD", [0, 0])[0] + \
            m["by_reason"].get("EOD_FORCED", [0, 0])[0]
        print(f"{label:34s} {m['n']:4d} {m['net_pnl']:10.0f} "
              f"{m['gross_pnl']:9.0f} {m['fees']:8.0f} {m['win_rate']:6.1f} "
              f"{m['payoff']:6.2f} {m['expectancy']:8.0f} "
              f"{100*eod/m['n']:5.0f} "
              f"{str(m['winning_days'])+'/'+str(m['losing_days']):>9s}")
        rows.append((label, m, rep))

    print("\nexit mix of the best few:")
    best = sorted([r for r in rows if r[1].get("n")],
                  key=lambda r: -r[1]["expectancy"])[:4]
    for label, m, _ in best:
        print(f"  {label:34s} {m['by_reason']}")

    # A variant can show a positive number and still be nothing. Run every one
    # through the same gate the live trader uses, so a small-sample or
    # EOD-drift-driven result cannot be mistaken for an edge.
    try:
        from preflight import evaluate as gate_evaluate
    except ImportError:
        return
    print("\npre-flight gate verdict per variant:")
    for label, m, _ in rows:
        if not m.get("n"):
            continue
        passed, reasons = gate_evaluate(m)
        eod = (m["by_reason"].get("EOD", [0, 0])[0]
               + m["by_reason"].get("EOD_FORCED", [0, 0])[0])
        note = "PASS" if passed else "FAIL: " + "; ".join(reasons)
        print(f"  {label:34s} (EOD {100*eod/m['n']:.0f}% of exits) {note}")


if __name__ == "__main__":
    main()

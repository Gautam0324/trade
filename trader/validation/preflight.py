#!/usr/bin/env python3
"""
Pre-flight gate.

Replays the current strategy and configuration over the archived out-of-sample
bars and decides whether this build is allowed to trade. Writes its verdict to
validation/preflight_result.json, which the live trader reads at startup.

Exit code 0 = PASS, 1 = FAIL, 2 = could not evaluate.

Why this exists
---------------
Every parameter change in this project so far went straight to the live paper
session, so the only feedback was the next day's P&L, mixed in with an earlier
accounting bug that made the whole curve look profitable. Measuring first is the
one change that would have caught all of it.

The thresholds below are deliberately plain: a strategy must have POSITIVE net
expectancy per trade on out-of-sample data, over a usable sample, with its
gross edge large enough that costs do not consume it. A strategy that cannot
clear this on history has no business risking money forward.
"""

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from replay_harness import run_once, print_report  # noqa: E402

RESULT_PATH = HERE / "preflight_result.json"

# A build must clear all of these to be allowed to trade.
THRESHOLDS = {
    "min_trades": 60,            # enough of a sample to mean anything
    "min_expectancy": 0.0,       # net rupees per trade, after all costs
    "min_gross_expectancy": 0.0,  # the raw edge must exist before costs too
    "max_fee_share_of_gross": 0.5,  # costs may not exceed half the gross edge
    "min_profitable_day_share": 0.45,
}


def evaluate(metrics):
    """Returns (passed, [failure reasons])."""
    reasons = []
    n = metrics.get("n", 0)
    if n < THRESHOLDS["min_trades"]:
        reasons.append(
            f"sample too small: {n} trades < {THRESHOLDS['min_trades']}")
        return False, reasons

    if metrics["expectancy"] <= THRESHOLDS["min_expectancy"]:
        reasons.append(
            f"net expectancy Rs {metrics['expectancy']:.2f}/trade is not above "
            f"Rs {THRESHOLDS['min_expectancy']:.2f}")

    if metrics["gross_expectancy"] <= THRESHOLDS["min_gross_expectancy"]:
        reasons.append(
            f"gross expectancy Rs {metrics['gross_expectancy']:.2f}/trade shows no "
            f"edge even before costs: the entry signal, not the cost model, is the problem")

    fee_share = metrics.get("fee_share_of_gross")
    if metrics["gross_pnl"] > 0 and fee_share is not None:
        if fee_share > THRESHOLDS["max_fee_share_of_gross"]:
            reasons.append(
                f"costs consume {fee_share:.2f}x the gross edge "
                f"(limit {THRESHOLDS['max_fee_share_of_gross']})")

    days = metrics["winning_days"] + metrics["losing_days"]
    if days:
        share = metrics["winning_days"] / days
        if share < THRESHOLDS["min_profitable_day_share"]:
            reasons.append(
                f"only {share:.0%} of sessions profitable "
                f"(limit {THRESHOLDS['min_profitable_day_share']:.0%})")

    return len(reasons) == 0, reasons


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()

    try:
        metrics, funnel, _rep = run_once({}, "PRE-FLIGHT (out-of-sample replay)")
    except Exception as e:  # data missing, engine raising, etc.
        RESULT_PATH.write_text(json.dumps({
            "passed": False,
            "error": f"{type(e).__name__}: {e}",
            "evaluated_at": datetime.now(timezone.utc).isoformat(),
        }, indent=2), encoding="utf-8")
        print(f"PRE-FLIGHT COULD NOT RUN: {type(e).__name__}: {e}")
        return 2

    passed, reasons = evaluate(metrics)

    RESULT_PATH.write_text(json.dumps({
        "passed": passed,
        "reasons": reasons,
        "thresholds": THRESHOLDS,
        "metrics": metrics,
        "funnel": funnel,
        "evaluated_at": datetime.now(timezone.utc).isoformat(),
    }, indent=2), encoding="utf-8")

    if not a.quiet:
        print_report(metrics, funnel)

    print()
    if passed:
        print("PRE-FLIGHT: PASS - this build may trade.")
        return 0

    print("PRE-FLIGHT: FAIL - this build must not trade.")
    for r in reasons:
        print(f"  - {r}")
    print(f"\nverdict written to {RESULT_PATH}")
    return 1


if __name__ == "__main__":
    sys.exit(main())

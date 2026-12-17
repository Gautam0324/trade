# Strategy validation

Tools to measure a strategy change **before** it reaches the live paper session.

Until December 2026 every parameter change in this project went straight to
live. The only feedback was the next day's P&L, and that feedback was itself
corrupted: a SELL-side P&L bug (fixed in `eb4fe6b`) had inflated the equity curve
by roughly 23 lakh, so a strategy with no measurable edge looked like a winner
for weeks. These tools exist so that cannot happen again.

## Data

`trader/historical_data/*_5m.csv` holds 60 sessions of 5-minute bars
(2026-07-31 to 2026-10-27) for HDFCBANK, ICICIBANK, INFY, RELIANCE, SBIN and TCS,
plus NSEI as the benchmark. That window ends before live trading began, so it is
genuinely out of sample for everything measured here.

## The tools

| Script | Question it answers |
|---|---|
| `preflight.py` | May this build trade? Writes `preflight_result.json`; exit 0 pass, 1 fail. |
| `replay_harness.py` | What would this exact config have done over those 60 sessions? |
| `sweep.py` | Which of several parameter hypotheses helps, if any? |
| `edge_test.py` | Does price actually move the signalled way, stops and fees aside? |
| `edge_probe.py` | Does *any* simple standard signal have an edge on these bars? |
| `horizon_test.py` | Does the edge grow faster than the cost as holding time grows? |

Run them from the `trader/` directory:

```
python validation/preflight.py
python validation/replay_harness.py --min-sl-pct 0.012 --reward-risk 2.0
python validation/sweep.py
```

## How the harness differs from the live bot, on purpose

The harness is stricter, so a result here should be achievable in reality:

* The live bot records its fill at the **close of the confirmation bar**, a price
  that has already passed by the time the bot reacts. The harness fills at the
  **open of the following bar**.
* If a bar touches both the stop and the target, the harness assumes the stop
  went first.
* A bar that gaps through the stop fills at that bar's open, not at the stop.
* All fees and slippage come from the production `CostModel`.

It calls the real `StrategyEngine`, `RiskEngine` and `CostModel` rather than
reimplementing them, so it automatically tracks changes to those modules.
Stop/target geometry is read from `config.json` (`min_sl_pct`,
`min_reward_risk`) for the same reason.

## The gate

`multi_live_trader.py` calls `check_preflight()` on startup and exits if the
stored verdict is missing or failing. To trade a known-losing build on purpose,
set `"require_preflight_pass": false` in `config.json`.

Thresholds live in `preflight.py`. A build must show positive **net** expectancy
per trade, positive **gross** expectancy (an edge that exists before costs), a
usable sample, and costs that do not eat more than half the gross edge.

## Current verdict (December 2026)

The CONFLUENCE equity strategy **fails** this gate, and the reason is not the
parameters:

* Mean signed forward return after a signal is 0 to -2 bps at every horizon from
  5 minutes to 2 hours, against an 11.1 bps round-trip cost. Versus the
  unconditional null the edge is 0.05 to 2.7 bps, with t-statistics from 0.27 up.
* The engine fired on 23.8% of all eligible bars, so it was closer to a
  coin-flip generator than a setup filter.
* `sweep.py` found no parameter combination that turns it positive. Tightening
  confluence, widening the stop, moving the target and cutting entry hours all
  reduce the size of the loss without changing its sign.

`edge_probe.py` does find real, significant momentum edge on these names
(opening-range breakout +3.5 bps at t=12.1; VWAP momentum +2.9 bps at t=14.9),
but every candidate is still net-negative against the 11.1 bps cost, and
`horizon_test.py` shows the edge does not grow fast enough with holding time to
catch up. Any replacement strategy has to clear roughly 11 bps net per round
trip; that is the number to design against.

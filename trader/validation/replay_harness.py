#!/usr/bin/env python3
"""
Deterministic Replay Harness for the Equity Intraday Strategy.

Purpose
-------
Replays archived 5-minute OHLCV bars through the REAL production code paths
(strategy_engine.StrategyEngine.evaluate, risk_engine.RiskEngine.evaluate_order_risk,
cost_model.CostModel) so that a configuration or strategy change can be measured
BEFORE it is pushed to the live paper session.

It intentionally does NOT re-implement the strategy. If the strategy changes,
this harness automatically tests the new behaviour.

Realism rules enforced here (and deliberately stricter than the live bot):
  * Signal is produced on a CLOSED bar.
  * Confirmation is checked on the NEXT closed bar (close beyond trigger).
  * Entry fills at the OPEN of the bar AFTER confirmation (no close-of-signal-bar
    look-ahead; the live bot fills at the confirmation bar's close, which is
    not reachable in reality).
  * Intrabar exits resolve conservatively: if stop and target are both touched
    in one bar, the stop is assumed hit first.
  * A bar that gaps through the stop fills at that bar's open, not at the stop.
  * All fees/slippage come from the production CostModel.

Usage
-----
    python validation/replay_harness.py                       # default config
    python validation/replay_harness.py --min-sl-pct 0.009    # override
    python validation/replay_harness.py --json out.json
"""

import argparse
import csv
import json
import math
import os
import sys
from collections import defaultdict
from pathlib import Path

TRADER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(TRADER_DIR))

from strategy_engine import StrategyEngine  # noqa: E402
from risk_engine import RiskEngine  # noqa: E402
from cost_model import CostModel  # noqa: E402

DATA_DIR = TRADER_DIR / "historical_data"

# Archived 5m files -> trading symbol. TCS_BO excluded (duplicate listing of TCS_NS).
SYMBOL_FILES = {
    "HDFCBANK": "HDFCBANK_NS_5m.csv",
    "ICICIBANK": "ICICIBANK_NS_5m.csv",
    "INFY": "INFY_NS_5m.csv",
    "RELIANCE": "RELIANCE_NS_5m.csv",
    "SBIN": "SBIN_NS_5m.csv",
    "TCS": "TCS_NS_5m.csv",
}
BENCHMARK_FILE = "NSEI_5m.csv"

# Number of prior-session bars pre-loaded before the first signal of a day, so the
# indicator warm-up matches the live bot's multi-day 5m seed.
WARMUP_BARS = 120


# ---------------------------------------------------------------------------
# Data loading
# ---------------------------------------------------------------------------

def load_bars(path):
    """Returns {date: [[ts, o, h, l, c, v], ...]} with malformed/duplicate rows dropped."""
    days = defaultdict(list)
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        for row in csv.DictReader(f):
            stamp = row.get("date") or ""
            if len(stamp) < 16:
                continue
            day, hhmm = stamp[:10], stamp[11:16]
            # Archive contains stray partial rows such as 14:51:02; keep 5m grid only.
            try:
                if int(hhmm[3:5]) % 5 != 0:
                    continue
            except ValueError:
                continue
            try:
                o, h, l, c = (float(row["open"]), float(row["high"]),
                              float(row["low"]), float(row["close"]))
                v = float(row.get("volume") or 0.0)
            except (TypeError, ValueError):
                continue
            if min(o, h, l, c) <= 0 or h < l:
                continue
            days[day].append([f"{day}T{hhmm}", o, h, l, c, v])
    for day in days:
        days[day].sort(key=lambda b: b[0])
        seen, unique = set(), []
        for b in days[day]:
            if b[0] in seen:
                continue
            seen.add(b[0])
            unique.append(b)
        days[day] = unique
    return dict(days)


def to_dict(bars):
    return {
        "timestamp": [b[0] for b in bars],
        "open": [b[1] for b in bars],
        "high": [b[2] for b in bars],
        "low": [b[3] for b in bars],
        "close": [b[4] for b in bars],
        "volume": [b[5] for b in bars],
    }


def bar_time(bar):
    return bar[0].split("T")[1][:5]


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------

class Replay:
    def __init__(self, cfg):
        self.cfg = cfg
        self.strategy = StrategyEngine(cfg)
        self.risk = RiskEngine(cfg)
        self.costs = CostModel(cfg)

        self.min_sl_pct = float(cfg["min_sl_pct"])
        self.rr = float(cfg["reward_risk"])
        self.no_entry_before = cfg["no_entries_before"]
        self.no_entry_after = cfg["no_entries_after"]
        self.flat_by = cfg["flat_by"]
        self.cooldown_bars = int(cfg["cooldown_bars"])
        self.max_open = int(cfg["max_open_positions"])
        self.capital = float(cfg["budget"])

        self.trades = []
        self.signals = 0
        self.confirmed = 0
        self.risk_blocked = 0
        self.unconfirmed = 0

    # -- position lifecycle -------------------------------------------------

    def _levels(self, side, fill):
        risk_pts = round(fill * self.min_sl_pct, 2)
        if side == "BUY":
            return round(fill - risk_pts, 2), round(fill + risk_pts * self.rr, 2), risk_pts
        return round(fill + risk_pts, 2), round(fill - risk_pts * self.rr, 2), risk_pts

    def _exit_on_bar(self, pos, bar, is_last_bar_of_day, tstr):
        """Returns (exit_price, reason) or (None, None). Conservative intrabar resolution."""
        o, h, l, c = bar[1], bar[2], bar[3], bar[4]
        sl, tgt = pos["sl"], pos["tgt"]

        if pos["side"] == "BUY":
            stop_hit, tgt_hit = l <= sl, h >= tgt
        else:
            stop_hit, tgt_hit = h >= sl, l <= tgt

        if stop_hit:
            # Gap through the stop fills at the open, otherwise at the stop level.
            if pos["side"] == "BUY":
                px = o if o < sl else sl
            else:
                px = o if o > sl else sl
            return px, "STOP" if not tgt_hit else "STOP_AMBIGUOUS"
        if tgt_hit:
            if pos["side"] == "BUY":
                px = o if o > tgt else tgt
            else:
                px = o if o < tgt else tgt
            return px, "TARGET"
        if tstr >= self.flat_by or is_last_bar_of_day:
            return c, "EOD"
        return None, None

    def _book(self, pos, exit_px, reason, exit_bar):
        rt = self.costs.calculate_roundtrip_cost(
            pos["side"], pos["entry"], exit_px, pos["qty"], pos["exchange"])
        self.trades.append({
            "symbol": pos["symbol"],
            "side": pos["side"],
            "qty": pos["qty"],
            "entry": pos["entry"],
            "exit": exit_px,
            "sl": pos["sl"],
            "tgt": pos["tgt"],
            "date": pos["date"],
            "entry_time": pos["entry_time"],
            "exit_time": bar_time(exit_bar),
            "gross": rt["gross_pnl"],
            "fees": rt["total_costs"],
            "net": rt["net_pnl"],
            "reason": reason,
            "notional": round(pos["entry"] * pos["qty"], 2),
            "risk_pts": pos["risk_pts"],
        })

    # -- main loop ----------------------------------------------------------

    def run(self, per_symbol_days, bench_days, days):
        equity = self.capital
        peak = equity
        max_dd = 0.0
        self.daily = {}

        for day in days:
            bench_today = bench_days.get(day, [])
            # Rolling warm-up history per symbol (prior sessions).
            open_pos = {}
            cooldown = defaultdict(int)
            day_realized = 0.0
            day_trades = 0
            day_orders = 0
            pending = {}
            armed = {}  # symbol -> (fill next bar) order dict

            # Pre-compute per-symbol bar list for the day plus warm-up tail.
            series = {}
            for sym, by_day in per_symbol_days.items():
                today = by_day.get(day)
                if not today:
                    continue
                hist = []
                for prev in reversed([d for d in days if d < day]):
                    hist = by_day.get(prev, []) + hist
                    if len(hist) >= WARMUP_BARS:
                        break
                series[sym] = (hist[-WARMUP_BARS:], today)

            if not series:
                continue

            n_bars = max(len(v[1]) for v in series.values())

            for i in range(n_bars):
                for sym, (hist, today) in series.items():
                    if i >= len(today):
                        continue
                    bar = today[i]
                    tstr = bar_time(bar)
                    exch = "NSE"

                    # 1. Fill an armed order at this bar's open.
                    if sym in armed and sym not in open_pos:
                        order = armed.pop(sym)
                        fill = bar[1]
                        sl, tgt, risk_pts = self._levels(order["side"], fill)
                        state = self._risk_state(equity, open_pos, day_realized,
                                                 day_trades, day_orders)
                        verdict = self.risk.evaluate_order_risk(
                            symbol=sym, side=order["side"], entry_price=fill,
                            stop_loss=sl, target_price=tgt, **state)
                        if verdict.get("passed") and verdict.get("quantity", 0) > 0:
                            open_pos[sym] = {
                                "symbol": sym, "side": order["side"], "entry": fill,
                                "sl": sl, "tgt": tgt, "qty": int(verdict["quantity"]),
                                "date": day, "entry_time": tstr, "exchange": exch,
                                "risk_pts": risk_pts,
                            }
                            day_orders += 1
                            self.confirmed += 1
                        else:
                            self.risk_blocked += 1

                    # 2. Manage an open position on this bar.
                    if sym in open_pos:
                        pos = open_pos[sym]
                        if pos["entry_time"] != tstr:  # no same-bar entry+exit
                            px, reason = self._exit_on_bar(
                                pos, bar, i == len(today) - 1, tstr)
                            if px is not None:
                                self._book(pos, px, reason, bar)
                                t = self.trades[-1]
                                equity += t["net"]
                                day_realized += t["net"]
                                day_trades += 1
                                cooldown[sym] = self.cooldown_bars
                                del open_pos[sym]
                                peak = max(peak, equity)
                                max_dd = max(max_dd, peak - equity)
                        continue

                    # 3. Confirm a pending signal on this closed bar.
                    if sym in pending:
                        ps = pending[sym]
                        if ps["age"] >= int(self.cfg["confirmation_window_bars"]):
                            del pending[sym]
                            self.unconfirmed += 1
                        else:
                            ps["age"] += 1
                            ok = (bar[4] > ps["trigger"] if ps["side"] == "BUY"
                                  else bar[4] < ps["trigger"])
                            if ok and tstr < self.no_entry_after:
                                armed[sym] = {"side": ps["side"]}
                                del pending[sym]
                            continue

                    # 4. Look for a new signal.
                    if cooldown[sym] > 0:
                        cooldown[sym] -= 1
                        continue
                    if not (self.no_entry_before <= tstr < self.no_entry_after):
                        continue
                    if len(open_pos) + len(armed) >= self.max_open:
                        continue

                    window = hist + today[: i + 1]
                    if len(window) < 40:
                        continue
                    bench_window = None
                    if bench_today:
                        bench_hist = []
                        for prev in reversed([d for d in days if d < day]):
                            bench_hist = bench_days.get(prev, []) + bench_hist
                            if len(bench_hist) >= WARMUP_BARS:
                                break
                        bench_window = to_dict(
                            bench_hist[-WARMUP_BARS:] + bench_today[: i + 1])

                    sig = self.strategy.evaluate(
                        sym, to_dict(window), exchange=exch,
                        benchmark_bars=bench_window)
                    if not isinstance(sig, dict):
                        continue
                    if sig.get("direction") not in ("LONG", "SHORT"):
                        continue

                    self.signals += 1
                    side = "BUY" if sig["direction"] == "LONG" else "SELL"
                    trigger = sig.get("entry_trigger") or (
                        bar[2] if side == "BUY" else bar[3])
                    pending[sym] = {"side": side, "trigger": float(trigger), "age": 0}

            # Force-close anything still open at session end.
            for sym, pos in list(open_pos.items()):
                last = series[sym][1][-1]
                self._book(pos, last[4], "EOD_FORCED", last)
                t = self.trades[-1]
                equity += t["net"]
                day_realized += t["net"]
                del open_pos[sym]

            self.daily[day] = round(day_realized, 2)

        return {"equity": equity, "max_dd": max_dd}

    def _risk_state(self, equity, open_pos, day_realized, day_trades, day_orders):
        deployed = sum(p["entry"] * p["qty"] for p in open_pos.values())
        return {
            "available_cash": max(0.0, equity - deployed),
            "daily_realized_loss": day_realized,
            "current_trades_count": day_trades,
            "current_open_positions_count": len(open_pos),
            "unrealized_loss": 0.0,
            "existing_symbols": list(open_pos.keys()),
            "today_orders_count": day_orders,
            "deployed_cash": deployed,
        }


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

def metrics(trades, daily, capital, label=""):
    if not trades:
        return {"label": label, "n": 0}
    net = [t["net"] for t in trades]
    gross = [t["gross"] for t in trades]
    fees = sum(t["fees"] for t in trades)
    wins = [x for x in net if x > 0]
    losses = [x for x in net if x <= 0]
    gw = [x for x in gross if x > 0]
    gl = [x for x in gross if x <= 0]
    avg_w = sum(wins) / len(wins) if wins else 0.0
    avg_l = sum(losses) / len(losses) if losses else 0.0
    payoff = (avg_w / abs(avg_l)) if losses and avg_l else 0.0
    gross_payoff = ((sum(gw) / len(gw)) / abs(sum(gl) / len(gl))) if gl and gw else 0.0
    day_vals = list(daily.values())
    peak = cum = 0.0
    dd = 0.0
    for v in day_vals:
        cum += v
        peak = max(peak, cum)
        dd = max(dd, peak - cum)
    reasons = defaultdict(lambda: [0, 0.0])
    for t in trades:
        reasons[t["reason"]][0] += 1
        reasons[t["reason"]][1] += t["net"]
    return {
        "label": label,
        "n": len(trades),
        "net_pnl": round(sum(net), 2),
        "gross_pnl": round(sum(gross), 2),
        "fees": round(fees, 2),
        "win_rate": round(100 * len(wins) / len(net), 2),
        "gross_win_rate": round(100 * len(gw) / len(gross), 2),
        "avg_win": round(avg_w, 2),
        "avg_loss": round(avg_l, 2),
        "payoff": round(payoff, 3),
        "gross_payoff": round(gross_payoff, 3),
        "expectancy": round(sum(net) / len(net), 2),
        "gross_expectancy": round(sum(gross) / len(gross), 2),
        "breakeven_wr_needed": round(100 / (1 + payoff), 2) if payoff else None,
        "trading_days": len(day_vals),
        "trades_per_day": round(len(trades) / max(1, len(day_vals)), 2),
        "winning_days": len([v for v in day_vals if v > 0]),
        "losing_days": len([v for v in day_vals if v < 0]),
        "max_daily_dd": round(dd, 2),
        "return_pct": round(100 * sum(net) / capital, 3),
        "fee_share_of_gross": (round(abs(fees / sum(gross)), 2)
                               if sum(gross) else None),
        "by_reason": {k: [v[0], round(v[1], 2)] for k, v in sorted(reasons.items())},
    }


def print_report(m, funnel=None):
    if not m.get("n"):
        print(f"  {m.get('label','')}: no trades")
        return
    print(f"\n=== {m['label']} ===")
    print(f"  trades            {m['n']}  ({m['trades_per_day']}/day over "
          f"{m['trading_days']} days)")
    print(f"  net PnL           Rs {m['net_pnl']:,.2f}   ({m['return_pct']:+.3f}% of capital)")
    print(f"  gross PnL         Rs {m['gross_pnl']:,.2f}")
    print(f"  fees              Rs {m['fees']:,.2f}"
          + (f"   ({m['fee_share_of_gross']}x the gross edge)"
             if m['fee_share_of_gross'] is not None else ""))
    print(f"  win rate          {m['win_rate']}%   (gross {m['gross_win_rate']}%)")
    print(f"  avg win / loss    {m['avg_win']:,.2f} / {m['avg_loss']:,.2f}")
    print(f"  payoff            {m['payoff']}   (gross {m['gross_payoff']})")
    print(f"  expectancy        Rs {m['expectancy']:,.2f}/trade"
          f"   (gross Rs {m['gross_expectancy']:,.2f})")
    if m["breakeven_wr_needed"]:
        print(f"  breakeven WR      {m['breakeven_wr_needed']}%  "
              f"(actual {m['win_rate']}%)")
    print(f"  day W/L           {m['winning_days']}W / {m['losing_days']}L"
          f"   max daily DD Rs {m['max_daily_dd']:,.2f}")
    print(f"  exits             {m['by_reason']}")
    if funnel:
        print(f"  funnel            signals={funnel['signals']} "
              f"confirmed={funnel['confirmed']} "
              f"risk_blocked={funnel['risk_blocked']} "
              f"expired={funnel['unconfirmed']}")


def base_config(overrides=None):
    with open(TRADER_DIR / "config.json", "r", encoding="utf-8") as f:
        cfg = json.load(f)
    cfg.update({
        # Geometry comes from config.json so the harness tests what actually runs.
        "min_sl_pct": float(cfg.get("min_sl_pct", 0.0070)),
        "reward_risk": float(cfg.get("min_reward_risk", 1.5)),
        "cooldown_bars": 3,
        "confirmation_window_bars": 2,
        "max_open_positions": int(cfg.get("max_open_positions", 3)),
        "no_entries_before": cfg.get("no_entries_before", "09:30"),
        "no_entries_after": cfg.get("no_entries_after", "14:30"),
        "flat_by": cfg.get("flat_by", "15:20"),
    })
    if overrides:
        cfg.update(overrides)
    return cfg


def run_once(overrides=None, label="run"):
    cfg = base_config(overrides)
    per_symbol = {s: load_bars(DATA_DIR / f) for s, f in SYMBOL_FILES.items()
                  if (DATA_DIR / f).exists()}
    bench = load_bars(DATA_DIR / BENCHMARK_FILE)
    days = sorted(set().union(*[set(d.keys()) for d in per_symbol.values()]))
    rep = Replay(cfg)
    rep.run(per_symbol, bench, days)
    m = metrics(rep.trades, rep.daily, cfg["budget"], label)
    funnel = {"signals": rep.signals, "confirmed": rep.confirmed,
              "risk_blocked": rep.risk_blocked, "unconfirmed": rep.unconfirmed}
    return m, funnel, rep


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-sl-pct", type=float, default=None)
    ap.add_argument("--reward-risk", type=float, default=None)
    ap.add_argument("--min-confluence-score", type=float, default=None)
    ap.add_argument("--min-confluence-strategies", type=int, default=None)
    ap.add_argument("--cooldown-bars", type=int, default=None)
    ap.add_argument("--no-entries-after", default=None)
    ap.add_argument("--label", default="replay")
    ap.add_argument("--json", default=None)
    a = ap.parse_args()

    ov = {}
    if a.min_sl_pct is not None:
        ov["min_sl_pct"] = a.min_sl_pct
    if a.reward_risk is not None:
        ov["reward_risk"] = a.reward_risk
    if a.min_confluence_score is not None:
        ov["min_confluence_score"] = a.min_confluence_score
    if a.min_confluence_strategies is not None:
        ov["min_confluence_strategies"] = a.min_confluence_strategies
    if a.cooldown_bars is not None:
        ov["cooldown_bars"] = a.cooldown_bars
    if a.no_entries_after is not None:
        ov["no_entries_after"] = a.no_entries_after

    m, funnel, rep = run_once(ov, a.label)
    print_report(m, funnel)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            json.dump({"metrics": m, "funnel": funnel, "trades": rep.trades,
                       "daily": rep.daily}, f, indent=2)
        print(f"\nwritten: {a.json}")


if __name__ == "__main__":
    main()

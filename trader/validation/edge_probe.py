#!/usr/bin/env python3
"""
Orthogonal edge probe.

The production CONFLUENCE engine has no measurable directional edge. Before
concluding that the whole approach has to change, this probe asks whether ANY
simple, standard intraday signal has an edge on the same bars, measured the
same way (signed forward return vs the unconditional null).

Each candidate is a pure, stateless predicate on closed bars. No stops, no
targets, no sizing. The point is to locate signal, not to build a system.

Read the output as: a candidate is only interesting if its edge over the null
is several times the 11.1 bps round-trip cost AND its t-stat is meaningful.
"""

import statistics
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from replay_harness import (  # noqa: E402
    DATA_DIR, SYMBOL_FILES, BENCHMARK_FILE, load_bars, bar_time,
)
import indicators  # noqa: E402

RT_COST_BPS = 11.1
HORIZON = 6  # 30 minutes


def pct(a, b):
    return (b - a) / a * 100.0 if a else 0.0


def build_features(today, prev_close):
    """Per-bar feature dict for one session."""
    o = [b[1] for b in today]
    h = [b[2] for b in today]
    lo = [b[3] for b in today]
    c = [b[4] for b in today]
    v = [b[5] for b in today]

    vwap = indicators.calculate_vwap(h, lo, c, v)
    rsi = indicators.calculate_rsi(c, 14)
    atr = indicators.calculate_atr(h, lo, c, 14)

    feats = []
    cum_v = 0.0
    for i in range(len(today)):
        cum_v += v[i]
        or_h = max(h[: min(6, i + 1)])
        or_l = min(lo[: min(6, i + 1)])
        f = {
            "i": i,
            "t": bar_time(today[i]),
            "o": o[i], "h": h[i], "l": lo[i], "c": c[i], "v": v[i],
            "day_open": o[0],
            "prev_close": prev_close,
            "gap_pct": pct(prev_close, o[0]) if prev_close else 0.0,
            "or_high": or_h,
            "or_low": or_l,
            "vwap": vwap[i] if vwap and i < len(vwap) else None,
            "rsi": rsi[i] if rsi and i < len(rsi) else None,
            "atr": atr[i] if atr and i < len(atr) else None,
            "ret_1": pct(c[i - 1], c[i]) if i >= 1 else 0.0,
            "ret_3": pct(c[i - 3], c[i]) if i >= 3 else 0.0,
            "ret_6": pct(c[i - 6], c[i]) if i >= 6 else 0.0,
            "avg_v20": (statistics.mean([x for x in v[max(0, i - 20):i] if x > 0])
                        if i >= 5 and any(x > 0 for x in v[max(0, i - 20):i]) else 0.0),
            "day_ret": pct(o[0], c[i]),
        }
        feats.append(f)
    return feats


# --- candidate signals: f(feature) -> "BUY" | "SELL" | None -----------------

def c_or_breakout(f):
    if f["i"] < 6 or f["t"] >= "14:00":
        return None
    if f["c"] > f["or_high"]:
        return "BUY"
    if f["c"] < f["or_low"]:
        return "SELL"
    return None


def c_or_fade(f):
    s = c_or_breakout(f)
    return {"BUY": "SELL", "SELL": "BUY"}.get(s) if s else None


def c_gap_fade(f):
    if f["i"] < 2 or f["i"] > 12 or abs(f["gap_pct"]) < 0.4:
        return None
    return "SELL" if f["gap_pct"] > 0 else "BUY"


def c_gap_continue(f):
    s = c_gap_fade(f)
    return {"BUY": "SELL", "SELL": "BUY"}.get(s) if s else None


def c_vwap_momentum(f):
    if not f["vwap"] or f["i"] < 6 or f["t"] >= "14:00":
        return None
    return "BUY" if f["c"] > f["vwap"] else "SELL"


def c_vwap_reversion(f):
    if not f["vwap"] or not f["atr"] or f["i"] < 12 or f["t"] >= "14:00":
        return None
    dev = (f["c"] - f["vwap"]) / f["atr"]
    if dev > 1.5:
        return "SELL"
    if dev < -1.5:
        return "BUY"
    return None


def c_short_momentum(f):
    if f["i"] < 6 or f["t"] >= "14:00" or abs(f["ret_3"]) < 0.25:
        return None
    return "BUY" if f["ret_3"] > 0 else "SELL"


def c_short_reversal(f):
    s = c_short_momentum(f)
    return {"BUY": "SELL", "SELL": "BUY"}.get(s) if s else None


def c_rsi_extreme_fade(f):
    if not f["rsi"] or f["i"] < 14 or f["t"] >= "14:00":
        return None
    if f["rsi"] > 75:
        return "SELL"
    if f["rsi"] < 25:
        return "BUY"
    return None


def c_volume_thrust(f):
    if f["avg_v20"] <= 0 or f["i"] < 10 or f["t"] >= "14:00":
        return None
    if f["v"] < 2.5 * f["avg_v20"] or abs(f["ret_1"]) < 0.15:
        return None
    return "BUY" if f["ret_1"] > 0 else "SELL"


def c_volume_thrust_fade(f):
    s = c_volume_thrust(f)
    return {"BUY": "SELL", "SELL": "BUY"}.get(s) if s else None


def c_last_hour_trend(f):
    if f["t"] < "13:30" or f["t"] >= "14:45":
        return None
    if abs(f["day_ret"]) < 0.3:
        return None
    return "BUY" if f["day_ret"] > 0 else "SELL"


CANDIDATES = {
    "opening range breakout": c_or_breakout,
    "opening range fade": c_or_fade,
    "gap fade": c_gap_fade,
    "gap continuation": c_gap_continue,
    "VWAP momentum (above/below)": c_vwap_momentum,
    "VWAP reversion (>1.5 ATR)": c_vwap_reversion,
    "15m momentum continuation": c_short_momentum,
    "15m momentum reversal": c_short_reversal,
    "RSI extreme fade": c_rsi_extreme_fade,
    "volume thrust continuation": c_volume_thrust,
    "volume thrust fade": c_volume_thrust_fade,
    "last-hour trend-day follow": c_last_hour_trend,
}


def main():
    per_symbol = {s: load_bars(DATA_DIR / f) for s, f in SYMBOL_FILES.items()
                  if (DATA_DIR / f).exists()}
    days = sorted(set().union(*[set(d.keys()) for d in per_symbol.values()]))

    results = defaultdict(list)
    null = []

    for sym, by_day in per_symbol.items():
        prev_c = None
        for day in days:
            today = by_day.get(day)
            if not today or len(today) < 30:
                prev_c = today[-1][4] if today else prev_c
                continue
            feats = build_features(today, prev_c)
            for f in feats:
                i = f["i"]
                j = min(i + HORIZON, len(today) - 1)
                if j <= i:
                    continue
                fwd = pct(today[i][4], today[j][4])
                if "09:30" <= f["t"] < "14:30":
                    null.append(fwd)
                for name, fn in CANDIDATES.items():
                    side = fn(f)
                    if side:
                        results[name].append(fwd if side == "BUY" else -fwd)
            prev_c = today[-1][4]

    nm = statistics.mean(null)
    print(f"sessions {len(days)}  symbols {len(per_symbol)}  "
          f"horizon {HORIZON*5}m  round-trip cost {RT_COST_BPS:.1f} bps")
    print(f"null (any bar, long): mean {nm*100:+.2f} bps  n={len(null)}\n")

    hdr = (f"{'candidate':30s} {'n':>6s} {'mean bps':>9s} {'hit%':>6s} "
           f"{'edge vs null':>12s} {'t-stat':>7s} {'net of cost':>11s}")
    print(hdr)
    print("-" * len(hdr))
    rows = []
    for name in CANDIDATES:
        v = results[name]
        if len(v) < 200:
            print(f"{name:30s} {len(v):6d}   (too few)")
            continue
        m = statistics.mean(v)
        sd = statistics.pstdev(v) or 1e-9
        t = (m - nm) / (sd / (len(v) ** 0.5))
        hit = 100 * len([x for x in v if x > 0]) / len(v)
        rows.append((m * 100 - RT_COST_BPS, name, len(v), m * 100, hit,
                     (m - nm) * 100, t))
    for netbps, name, n, mb, hit, edge, t in sorted(rows, reverse=True):
        print(f"{name:30s} {n:6d} {mb:9.2f} {hit:6.1f} {edge:12.2f} "
              f"{t:7.2f} {netbps:11.2f}")

    print("\nA candidate is only worth building on if 'net of cost' is clearly")
    print("positive AND t-stat is large. Anything near zero is noise.")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""
Horizon test: does the edge grow faster than the cost?

The round-trip transaction cost is paid ONCE per trade (~11.1 bps measured,
of which ~6.5 bps is irreducible for intraday equity: STT on the sell leg plus
modelled slippage). The directional edge, by contrast, accumulates with the
holding period.

So the decisive question for this system is not "which signal" but "how long".
This measures the two signals that showed real statistical significance
(opening-range breakout and VWAP momentum) across holding horizons from 30
minutes to several sessions, and reports edge net of a single round trip.

Multi-day horizons here are measured on close-to-close and therefore describe
a swing/positional book, not an intraday one. They also carry overnight gap
risk, which a stop cannot bound - that is reported separately as the share of
outcomes worse than -2%.
"""

import statistics
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from replay_harness import DATA_DIR, SYMBOL_FILES, load_bars, bar_time  # noqa: E402
import indicators  # noqa: E402

# Intraday horizons in 5m bars, then calendar-session horizons.
INTRADAY = [6, 12, 24, 48]          # 30m, 1h, 2h, 4h (= rest of session)
SESSIONS = [1, 2, 3, 5, 10]         # held N further sessions, close to close

RT_COST_BPS_INTRADAY = 11.1   # measured: brokerage+STT+exch+GST+stamp+slippage
RT_COST_BPS_DELIVERY = 24.0   # delivery STT is 0.1% per leg; far worse round trip


def pct(a, b):
    return (b - a) / a * 100.0 if a else 0.0


def main():
    per_symbol = {s: load_bars(DATA_DIR / f) for s, f in SYMBOL_FILES.items()
                  if (DATA_DIR / f).exists()}
    days = sorted(set().union(*[set(d.keys()) for d in per_symbol.values()]))

    intraday = defaultdict(lambda: defaultdict(list))
    sessional = defaultdict(lambda: defaultdict(list))
    null_intraday = defaultdict(list)
    null_session = defaultdict(list)

    for sym, by_day in per_symbol.items():
        closes_by_day = {d: by_day[d][-1][4] for d in days if by_day.get(d)}
        day_list = [d for d in days if by_day.get(d)]

        for di, day in enumerate(day_list):
            today = by_day[day]
            if len(today) < 30:
                continue
            h = [b[2] for b in today]
            lo = [b[3] for b in today]
            c = [b[4] for b in today]
            v = [b[5] for b in today]
            vwap = indicators.calculate_vwap(h, lo, c, v)

            for i in range(len(today)):
                t = bar_time(today[i])
                if not ("09:30" <= t < "14:30"):
                    continue
                if i < 6:
                    continue

                or_h = max(h[:6])
                or_l = min(lo[:6])
                vw = vwap[i] if vwap and i < len(vwap) else None

                sides = {}
                if c[i] > or_h:
                    sides["opening range breakout"] = "BUY"
                elif c[i] < or_l:
                    sides["opening range breakout"] = "SELL"
                if vw:
                    sides["VWAP momentum"] = "BUY" if c[i] > vw else "SELL"

                # intraday horizons
                for hz in INTRADAY:
                    j = min(i + hz, len(today) - 1)
                    if j <= i:
                        continue
                    fwd = pct(c[i], c[j])
                    null_intraday[hz].append(fwd)
                    for name, side in sides.items():
                        intraday[name][hz].append(fwd if side == "BUY" else -fwd)

                # sessional horizons (entry at this bar's close, exit at a later close)
                for ns in SESSIONS:
                    if di + ns >= len(day_list):
                        continue
                    exit_c = closes_by_day[day_list[di + ns]]
                    fwd = pct(c[i], exit_c)
                    null_session[ns].append(fwd)
                    for name, side in sides.items():
                        sessional[name][ns].append(fwd if side == "BUY" else -fwd)

    def block(title, data, nulls, keys, label_fn, cost_bps):
        print(f"\n{title}")
        hdr = (f"{'hold':>10s} {'n':>7s} {'mean bps':>9s} {'edge':>8s} "
               f"{'t':>6s} {'net of 1 RT':>12s} {'<-2% tail':>10s}")
        print(hdr)
        print("-" * len(hdr))
        for k in keys:
            v = data[k]
            nl = nulls[k]
            if len(v) < 300 or not nl:
                continue
            m = statistics.mean(v)
            nmv = statistics.mean(nl)
            sd = statistics.pstdev(v) or 1e-9
            t = (m - nmv) / (sd / (len(v) ** 0.5))
            tail = 100 * len([x for x in v if x < -2.0]) / len(v)
            print(f"{label_fn(k):>10s} {len(v):7d} {m*100:9.2f} "
                  f"{(m-nmv)*100:8.2f} {t:6.2f} {m*100-cost_bps:12.2f} "
                  f"{tail:9.1f}%")

    print(f"sessions {len(days)}  symbols {len(per_symbol)}")
    print(f"intraday round-trip cost {RT_COST_BPS_INTRADAY} bps | "
          f"delivery round-trip cost {RT_COST_BPS_DELIVERY} bps")

    for name in ["opening range breakout", "VWAP momentum"]:
        block(f"### {name} - INTRADAY (same session, intraday STT)",
              intraday[name], null_intraday, INTRADAY,
              lambda k: f"{k*5}m", RT_COST_BPS_INTRADAY)
        block(f"### {name} - HELD N SESSIONS (delivery STT, gap risk)",
              sessional[name], null_session, SESSIONS,
              lambda k: f"{k}d", RT_COST_BPS_DELIVERY)

    print("\nRead: 'net of 1 RT' is the mean per-trade result in bps after one")
    print("round trip. It must be clearly positive before any system is viable.")
    print("'<-2% tail' is the share of trades that lost more than 2% - for")
    print("multi-session holds this is gap risk a stop cannot bound.")


if __name__ == "__main__":
    main()

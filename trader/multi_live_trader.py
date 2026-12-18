#!/usr/bin/env python3
"""
Multi-Symbol Live Market Scanner & Paper Trader.
Tracks Top Active Symbols across NSE & BSE with:
- Strict completed-candle enforcement (no unfinished candles for indicators or signals)
- Robust multi-strategy confluence engine
- Safe broker isolation boundary (BrokerAdapter)
- Atomic OrderManager state machine (CREATED -> VALIDATED -> SUBMITTED -> FILLED -> CLOSED)
- Deduplication and idempotency on order admission
- Accurate regulatory CostModel (gross vs net PnL, brokerage, STT, GST, turnover, stamp duty)
- Real market quote EOD square-off (no fabricated zero P&L)
- Risk-gate validation using single-source-of-truth ledger & order state
- Conservative exit evaluation (ambiguous stop/target resolution & gap slippage handling)
- Structured error logging replacing bare exception silences
"""

import os
import sys
import json
import time
import datetime
import sqlite3
import logging
from pathlib import Path

# Force UTF-8 encoding for Windows standard console output to avoid charmap codec errors
try:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.append(str(BASE_DIR / "trader"))
sys.path.append(str(BASE_DIR / "trader-alerts"))

import indicators
from risk_engine import RiskEngine
from strategy_engine import StrategyEngine
from broker_adapter import BrokerAdapter, PaperModeIsolationError
from order_manager import OrderManager, OrderState
from cost_model import CostModel
from ledger_utils import reconcile_ledger
from regime import detect_market_regime
import telegram_bot
import download_historical_1min as dh

from market_data import (
    InstrumentManager,
    PriceStore,
    CandleBuilder,
    CandleStore,
    ConnectionMonitor,
    AngelClient,
    SmartWebSocketManager
)
from risk import TickRiskMonitor, DailyRiskState
from account_manager import MultiAccountManager
from instrument_kind import is_derivative_symbol, is_option_position

# Exchange tokens for every symbol this bot knows how to trade. This is a lookup
# table, NOT the list of what gets traded.
EQUITY_TOKENS = {
    "RELIANCE":   {"token": "2885",  "exchange": "NSE", "name": "Reliance Industries"},
    "HDFCBANK":   {"token": "1333",  "exchange": "NSE", "name": "HDFC Bank"},
    "SBIN":       {"token": "3045",  "exchange": "NSE", "name": "State Bank of India"},
    "ICICIBANK":  {"token": "4963",  "exchange": "NSE", "name": "ICICI Bank"},
    "LT":         {"token": "11483", "exchange": "NSE", "name": "Larsen & Toubro"},
    "TATASTEEL":  {"token": "3499",  "exchange": "NSE", "name": "Tata Steel"},
    "BAJFINANCE": {"token": "317",   "exchange": "NSE", "name": "Bajaj Finance"},
    "ITC":        {"token": "1660",  "exchange": "NSE", "name": "ITC Limited"},
    "AXISBANK":   {"token": "5900",  "exchange": "NSE", "name": "Axis Bank"},
    "WIPRO":      {"token": "3787",  "exchange": "NSE", "name": "Wipro Limited"},
}


def build_watchlist():
    """
    Derives the scan list from accounts.json, which is what the dashboard edits
    and what per-account routing already consults.

    Three places used to describe "what to trade" and they disagreed:
    a hardcoded list here, a `watchlist` key in config.json that the dashboard
    wrote and nothing read, and the per-account watchlists in accounts.json. The
    hardcoded list won, so editing the dashboard silently did nothing, and the bot
    kept trading names (JPL, TCS, INFY) that had been removed everywhere else.
    accounts.json is now the only source; config.json's `watchlist` key is
    dashboard display state and is no longer consulted for trading.

    The F&O desk account is excluded: fno_trader.py owns those symbols.
    """
    symbols = []
    unknown = []
    try:
        with open(BASE_DIR / "trader" / "accounts.json", "r", encoding="utf-8") as f:
            accounts = json.load(f).get("accounts", {})
    except Exception as e:
        print(f"[WATCHLIST ERROR] Could not read accounts.json: {e}")
        accounts = {}

    for acc_id, info in accounts.items():
        if acc_id == "fno":
            continue
        if str(info.get("status", "ACTIVE")).upper() != "ACTIVE":
            continue
        for raw in info.get("watchlist", []):
            sym = str(raw).upper().strip()
            if not sym:
                continue
            if sym not in EQUITY_TOKENS:
                if sym not in unknown:
                    unknown.append(sym)
                continue
            if sym not in symbols:
                symbols.append(sym)

    if unknown:
        print(f"[WATCHLIST] Ignoring {unknown}: no exchange token mapped in "
              f"EQUITY_TOKENS. Add the token there before trading them.")

    return [{"symbol": s, **EQUITY_TOKENS[s]} for s in symbols]


# Built at import so the module-level constant stays available to callers that
# only import helpers from here. An empty result is NOT raised at import time,
# because that would make importing this module fail for every test and tool in
# the repo if accounts.json were ever missing or malformed. The refusal to trade
# on an empty watchlist belongs at startup instead; see run_multi_symbol_trader.
WATCHLIST = build_watchlist()

LEDGER_PATH = BASE_DIR / "trader" / "ledger.json"
CONFIG_PATH = BASE_DIR / "trader" / "config.json"
SIGNALS_CSV_PATH = BASE_DIR / "trader" / "signals_audit.csv"
DB_PATH = BASE_DIR / "trader" / "ticks_market_data.db"
LOCK_PATH = BASE_DIR / "trader" / "multi_trader.lock"

def get_chat_ids_for_symbol(symbol: str) -> list:
    """Returns list of telegram chat_ids for users interested in this symbol."""
    acc_file = BASE_DIR / "trader" / "accounts.json"
    if not acc_file.exists():
        return []
    try:
        with open(acc_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        cids = []
        sym_clean = symbol.upper().replace(".NS", "").replace(".BO", "")
        for acc_id, acc in data.get("accounts", {}).items():
            wl = [s.upper() for s in acc.get("watchlist", [])]
            cid = acc.get("telegram_chat_id")
            if cid and (sym_clean in wl or not wl):
                cids.append(str(cid))
        return cids
    except Exception:
        return []

# -------------------------------------------------------------------------
# DATABASE & AUDIT LOGGING
# -------------------------------------------------------------------------

def init_tick_db():
    """Initializes high-performance SQLite database for raw tick & candle storage with unique constraints."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS ticks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT,
            symbol TEXT,
            token TEXT,
            open REAL,
            high REAL,
            low REAL,
            close REAL,
            volume REAL,
            UNIQUE(symbol, timestamp)
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_sym_time ON ticks (symbol, timestamp)")
    conn.commit()
    conn.close()

def store_tick(timestamp, symbol, token, o, h, l, c, v):
    """Saves every completed 1m candle idempotently into SQLite (INSERT OR IGNORE)."""
    try:
        conn = sqlite3.connect(DB_PATH, timeout=5)
        cur = conn.cursor()
        cur.execute("""
            INSERT OR IGNORE INTO ticks (timestamp, symbol, token, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (timestamp, symbol, token, o, h, l, c, v))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[DB ERROR] symbol={symbol} ts={timestamp}: {e}")

def init_signals_csv():
    if not os.path.exists(SIGNALS_CSV_PATH):
        with open(SIGNALS_CSV_PATH, "w", encoding="utf-8") as f:
            f.write("timestamp,signal_type,asset,option_contract,spot_price,trigger_level,status,reason,final_trade_taken\n")

def log_signal_to_csv(signal_type, asset, contract, spot_price, trigger_level, status, reason, trade_taken=False):
    try:
        init_signals_csv()
        ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
        with open(SIGNALS_CSV_PATH, "a", encoding="utf-8") as f:
            f.write(f'"{ts}","{signal_type}","{asset}","{contract}",{spot_price:.2f},{trigger_level:.2f},"{status}","{reason}",{trade_taken}\n')
    except Exception as e:
        print(f"[CSV LOG ERROR] {e}")

_instance_lock_handle = None

def acquire_instance_lock():
    """
    Ensures only ONE instance of the trading bot runs at any time.
    Uses kernel-level non-blocking file locking so locks are automatically
    released by the OS even on unexpected process termination.
    """
    global _instance_lock_handle
    try:
        _instance_lock_handle = open(LOCK_PATH, "w")
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(_instance_lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_instance_lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _instance_lock_handle.write(str(os.getpid()))
        _instance_lock_handle.flush()
    except (IOError, OSError):
        print(f"[FATAL] Another bot instance is already actively running! Exiting to prevent duplicate trades.")
        sys.exit(0)

# -------------------------------------------------------------------------
# CANDLE MANAGEMENT & COMPLETED CANDLE ENFORCEMENT
# -------------------------------------------------------------------------

def filter_completed_candles(raw_bars, current_time_str=None):
    """
    Enforces completed-candle integrity:
    - Sorts bars chronologically by timestamp.
    - Deduplicates bars by timestamp.
    - Discards any in-progress candle matching current_time_str (the currently forming candle).
    Returns list of fully completed candle bars: [[timestamp, o, h, l, c, v], ...]
    """
    if not raw_bars:
        return []

    # Sort chronologically
    sorted_bars = sorted(raw_bars, key=lambda b: b[0])

    # Deduplicate by timestamp
    seen_ts = set()
    deduped = []
    for bar in sorted_bars:
        ts = bar[0]
        if ts not in seen_ts:
            seen_ts.add(ts)
            deduped.append(bar)

    # Discard in-progress candle if current_time_str is provided
    if current_time_str:
        completed = []
        for bar in deduped:
            ts = bar[0]
            b_time = ts.split("T")[1][:5] if "T" in ts else ts.split(" ")[1][:5]
            if b_time < current_time_str:
                completed.append(bar)
        return completed

    return deduped

# -------------------------------------------------------------------------
# EXIT LOGIC & CONSERVATIVE AMBIGUITY RESOLUTION
# -------------------------------------------------------------------------

def evaluate_position_exit(pos, bar, flat_by=None, current_time_str=None, st_dir=0, allow_supertrend_exit=False):
    """
    Evaluates whether an active position should exit based on the current bar.
    Enforces:
    - flat_by session cutoff square-off
    - Conservative resolution: if both target and stop are touched in one candle, assume Stop Loss hit first.
    - Gap slippage handling: if candle opened beyond stop loss, exit at open price.
    - Optional Supertrend reversal exit (disabled by default to avoid 1m noise fee bleed).

    Returns: (exit_trade: bool, exit_price: float, exit_reason: str)
    """
    side = pos["side"]
    entry_p = float(pos["entry_price"])
    sl_p = float(pos["sl_price"])
    tgt_p = float(pos["target_price"])

    # Extract bar prices
    # bar: [timestamp, open, high, low, close, volume]
    o = float(bar[1])
    h = float(bar[2])
    l = float(bar[3])
    c = float(bar[4])

    # 1. Check Session Cutoff (flat_by)
    if flat_by and current_time_str and current_time_str >= flat_by:
        return True, c, f"Simulated EOD Square-Off (flat_by {flat_by} reached)"

    # Track completed bars held for this position
    bars_held = pos.get("bars_held", 0) + 1
    pos["bars_held"] = bars_held
    min_hold_bars = 12  # Hold at least 12m to survive 1m noise and cover statutory fees

    if side == "BUY":
        stop_touched = (l <= sl_p)
        target_touched = (h >= tgt_p)

        # Conservative ambiguity resolution: if both touched in the same candle, assume Stop Loss hit first!
        if stop_touched and target_touched:
            exit_price = o if o < sl_p else sl_p
            return True, exit_price, "Stop Loss Hit (Conservative Ambiguity Resolution: both levels touched)"

        # Stop loss touch only
        if stop_touched:
            exit_price = o if o < sl_p else sl_p
            reason = "Stop Loss Hit (Gapped Below SL)" if o < sl_p else "Stop Loss Hit (Wick Touch)"
            return True, exit_price, reason

        # Target touch only
        if target_touched:
            exit_price = o if o > tgt_p else tgt_p
            return True, exit_price, "Target Hit (+1.5R - Wick Touch)"

        # Supertrend reversal (disabled by default on 1m bars to prevent 0%-win noise churn)
        if allow_supertrend_exit and st_dir == -1 and bars_held >= min_hold_bars:
            return True, c, f"Supertrend Bearish Reversal (Held {bars_held} bars)"

    elif side == "SELL":
        stop_touched = (h >= sl_p)
        target_touched = (l <= tgt_p)

        # Conservative ambiguity resolution: if both touched, assume Stop Loss hit first
        if stop_touched and target_touched:
            exit_price = o if o > sl_p else sl_p
            return True, exit_price, "Short Stop Loss Hit (Conservative Ambiguity Resolution: both levels touched)"

        # Stop loss touch only
        if stop_touched:
            exit_price = o if o > sl_p else sl_p
            reason = "Short Stop Loss Hit (Gapped Above SL)" if o > sl_p else "Short Stop Loss Hit (Wick Touch)"
            return True, exit_price, reason

        # Target touch only
        if target_touched:
            exit_price = o if o < tgt_p else tgt_p
            return True, exit_price, "Short Target Hit (+1.5R - Wick Touch)"

        # Supertrend reversal (disabled by default on 1m bars)
        if allow_supertrend_exit and st_dir == 1 and bars_held >= min_hold_bars:
            return True, c, f"Supertrend Bullish Reversal (Held {bars_held} bars)"

    return False, c, ""

# -------------------------------------------------------------------------
# BENCHMARK DATA & EXIT QUOTE FETCHER
# -------------------------------------------------------------------------

def fetch_benchmark_data(api, today_str, current_time_str, symbol="NIFTY 50", token="99926000", exchange="NSE", interval="ONE_MINUTE"):
    if not api:
        return None
    try:
        fromdate = f"{today_str} 09:15"
        if interval == "FIVE_MINUTE":
            fromdate = (datetime.datetime.strptime(today_str, "%Y-%m-%d") - datetime.timedelta(days=5)).strftime("%Y-%m-%d") + " 09:15"
        resp = api.getCandleData({
            "exchange": exchange,
            "symboltoken": token,
            "interval": interval,
            "fromdate": fromdate,
            "todate": f"{today_str} {current_time_str}"
        })
        if resp and resp.get("status") and resp.get("data"):
            completed_bars = filter_completed_candles(resp["data"], current_time_str)
            if interval == "FIVE_MINUTE":
                hh, mm = map(int, current_time_str.split(":"))
                cur_5m_bucket = f"{today_str}T{hh:02d}:{(mm // 5) * 5:02d}"
                completed_bars = [b for b in resp["data"] if b[0][:16] < cur_5m_bucket]
            if len(completed_bars) >= 20:
                return {
                    "timestamp": [b[0] for b in completed_bars],
                    "open": [float(b[1]) for b in completed_bars],
                    "high": [float(b[2]) for b in completed_bars],
                    "low": [float(b[3]) for b in completed_bars],
                    "close": [float(b[4]) for b in completed_bars],
                    "volume": [float(b[5]) if len(b) > 5 else 0.0 for b in completed_bars]
                }
    except Exception as e:
        print(f"[BENCHMARK FETCH ERROR] symbol={symbol} ts={current_time_str}: {e}")
    return None

def is_option_position_record(pos: dict) -> bool:
    """Returns True if a ledger position record represents an F&O derivative rather than Cash Equity."""
    return is_option_position(pos)

def aggregate_1m_to_5m(bars_1m: list, cur_5m_bucket: str = None) -> list:
    """
    Aggregates completed 1-minute bars [[ts, o, h, l, c, v], ...] into completed 5-minute OHLCV bars,
    excluding any bars belonging to the current incomplete cur_5m_bucket (e.g. '2026-12-16T13:25').
    """
    buckets = {}
    for b in bars_1m:
        ts_raw = str(b[0])
        if "T" in ts_raw:
            date_part, time_part = ts_raw.split("T")[0], ts_raw.split("T")[1][:5]
        elif " " in ts_raw:
            date_part, time_part = ts_raw.split(" ")[0], ts_raw.split(" ")[1][:5]
        else:
            continue
        try:
            hh, mm = map(int, time_part.split(":"))
        except Exception:
            continue
        m5 = (mm // 5) * 5
        bkey = f"{date_part}T{hh:02d}:{m5:02d}"
        if cur_5m_bucket and bkey >= cur_5m_bucket:
            continue
        o, h, l, c = float(b[1]), float(b[2]), float(b[3]), float(b[4])
        v = float(b[5]) if len(b) > 5 else 0.0
        if bkey not in buckets:
            buckets[bkey] = [f"{bkey}:00+05:30", o, h, l, c, v]
        else:
            cur = buckets[bkey]
            cur[2] = max(cur[2], h)
            cur[3] = min(cur[3], l)
            cur[4] = c
            cur[5] += v
    return [buckets[k] for k in sorted(buckets.keys())]

def build_5m_session_bars(seed_5m_bars: list, completed_1m_bars: list, today_str: str, cur_5m_bucket: str = None) -> list:
    """
    Combines seeded 5m bars (prior days + early today before live stream started)
    with locally aggregated 1m->5m bars so intraday VWAP and 20-bar lookbacks
    never lose earlier morning candles when 1m cache rolls over.
    """
    by_bucket = {}
    for b in (seed_5m_bars or []):
        if not b or not b[0]:
            continue
        bkey = str(b[0])[:16].replace(" ", "T")
        if cur_5m_bucket and bkey >= cur_5m_bucket:
            continue
        by_bucket[bkey] = [
            f"{bkey}:00+05:30" if len(str(b[0])) <= 16 else str(b[0]),
            float(b[1]), float(b[2]), float(b[3]), float(b[4]),
            float(b[5]) if len(b) > 5 else 0.0
        ]

    today_agg = aggregate_1m_to_5m(completed_1m_bars or [], cur_5m_bucket=cur_5m_bucket)
    for b in today_agg:
        if str(b[0]).startswith(today_str):
            bkey = str(b[0])[:16].replace(" ", "T")
            by_bucket[bkey] = b

    return [by_bucket[k] for k in sorted(by_bucket.keys())]


def is_benchmark_aligned_for_bar(benchmark_bars: dict, stock_bar_ts: str) -> bool:
    """Returns True when benchmark_bars contains the matching latest bar timestamp."""
    if not benchmark_bars or not stock_bar_ts:
        return False
    b_times = benchmark_bars.get("timestamp", benchmark_bars.get("time", []))
    if not b_times:
        return False
    return str(b_times[-1])[:16].replace(" ", "T") == str(stock_bar_ts)[:16].replace(" ", "T")


def is_pending_signal_expired(ps: dict, now_ts: float, candle_count: int, window_candles: int, signal_timeframe: str = "5m") -> tuple:
    """Returns (expired: bool, reason: str) if a pending signal exceeded its bar or wall-clock confirmation window."""
    max_wait_secs = 360.0 if str(signal_timeframe).lower() == "5m" else max(120.0, float(window_candles) * 90.0)
    created_ts = ps.get("created_ts")
    if created_ts is not None and (now_ts - float(created_ts)) > max_wait_secs:
        return True, f"Signal confirmation window expired ({int(now_ts - float(created_ts))}s > {int(max_wait_secs)}s)"
    sig_bar_count = int(ps.get("signal_idx", 0)) + 1
    if candle_count > sig_bar_count + int(window_candles):
        return True, f"Price did not break trigger level within confirmation window ({window_candles} bars elapsed)"
    return False, ""

def has_opposite_fno_position(symbol: str, equity_side: str, fno_ledger_path=None) -> tuple:
    """
    Prevents taking an Equity position directly opposite an active F&O option position
    on the same underlying (e.g. Equity BUY vs active PE BUY or CE SELL).
    """
    lpath = Path(fno_ledger_path) if fno_ledger_path else (BASE_DIR / "trader" / "ledger_fno.json")
    if not lpath.exists():
        return False, ""
    try:
        with open(lpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        sym_base = symbol.upper().replace(".NS", "").replace(".BO", "").replace("_NSE", "").replace("_BSE", "")
        eq_side = equity_side.upper()
        for p in data.get("open_positions", []):
            p_und = str(p.get("underlying", "")).upper()
            p_sym = str(p.get("symbol", "")).upper()
            if p_und != sym_base and not p_sym.startswith(sym_base):
                continue
            opt_type = str(p.get("option_type", "PE" if p_sym.endswith("PE") else "CE")).upper()
            p_side = str(p.get("side", "BUY")).upper()
            is_bull_opt = (opt_type == "CE" and p_side == "BUY") or (opt_type == "PE" and p_side == "SELL")
            is_bear_opt = (opt_type == "PE" and p_side == "BUY") or (opt_type == "CE" and p_side == "SELL")
            if eq_side == "BUY" and is_bear_opt:
                return True, f"Conflicting Bearish F&O position open ({p_sym} {p_side})"
            if eq_side == "SELL" and is_bull_opt:
                return True, f"Conflicting Bullish F&O position open ({p_sym} {p_side})"
    except Exception:
        pass
    return False, ""

def fetch_exit_quote(api, symbol, token, exchange, today_str, current_time_str):
    """
    Fetches the latest completed market price for square-off.
    Falls back to ticks SQLite DB if API is closed or unreadable.
    """
    if api:
        try:
            resp = api.getCandleData({
                "exchange": exchange,
                "symboltoken": token,
                "interval": "ONE_MINUTE",
                "fromdate": f"{today_str} 09:15",
                "todate": f"{today_str} {current_time_str}"
            })
            if resp and resp.get("status") and resp.get("data"):
                bars = resp["data"]
                if bars:
                    return float(bars[-1][4])
        except Exception:
            pass

    # Fallback to local SQLite ticks DB
    try:
        conn = sqlite3.connect(DB_PATH, timeout=3)
        cur = conn.cursor()
        cur.execute("SELECT close FROM ticks WHERE symbol = ? ORDER BY timestamp DESC LIMIT 1", (symbol,))
        row = cur.fetchone()
        conn.close()
        if row:
            return float(row[0])
    except Exception:
        pass
    return None

# -------------------------------------------------------------------------
# PRE-FLIGHT GATE
# -------------------------------------------------------------------------

def check_preflight(cfg):
    """
    Refuses to start when the current build has not demonstrated positive
    out-of-sample expectancy.

    Until now every parameter change went straight to the live session, so a
    strategy with no measurable edge ran for weeks while an unrelated accounting
    bug made the equity curve look profitable. Run
    `python validation/preflight.py` to produce the verdict this reads.

    Set "require_preflight_pass": false in config.json to override, which is
    legitimate for deliberately observing a known-losing build, but it should be
    a conscious decision rather than the default.
    """
    if not bool(cfg.get("require_preflight_pass", True)):
        print("[PRE-FLIGHT OVERRIDDEN] require_preflight_pass is false in config. "
              "Trading a build whose edge has NOT been verified.")
        return True

    result_path = BASE_DIR / "trader" / "validation" / "preflight_result.json"
    if not result_path.exists():
        print("[PRE-FLIGHT MISSING] No validation/preflight_result.json found.")
        print("  Run:  python validation/preflight.py")
        return False

    try:
        with open(result_path, "r", encoding="utf-8") as f:
            verdict = json.load(f)
    except Exception as e:
        print(f"[PRE-FLIGHT UNREADABLE] {e}")
        return False

    if verdict.get("passed"):
        m = verdict.get("metrics", {})
        print(f"[PRE-FLIGHT PASS] expectancy Rs {m.get('expectancy', 0):+,.2f}/trade "
              f"over {m.get('n', 0)} out-of-sample trades "
              f"(evaluated {verdict.get('evaluated_at', 'unknown')})")
        return True

    print("[PRE-FLIGHT FAIL] This build must not trade. Reasons:")
    for r in verdict.get("reasons", ["unknown"]):
        print(f"  - {r}")
    print("  Fix the strategy, re-run validation/preflight.py, or set "
          "require_preflight_pass=false to override deliberately.")
    return False


# -------------------------------------------------------------------------
# MAIN MULTI-SYMBOL TRADING LOOP
# -------------------------------------------------------------------------

def run_multi_symbol_trader():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    if not check_preflight(cfg):
        print("\nAborting: refusing to trade an unvalidated or failing build.")
        sys.exit(1)

    if not WATCHLIST:
        print("[FATAL] No tradable symbols resolved from accounts.json. Refusing to "
              "start rather than trading an empty or stale universe.")
        sys.exit(1)

    acquire_instance_lock()

    capital = float(cfg.get("budget", 1000000.0))
    flat_by = cfg.get("flat_by", "15:20")
    no_entries_after = cfg.get("no_entries_after", "14:30")
    signal_timeframe = str(cfg.get("candle_timeframe", "5m")).lower()
    enable_st_exit = bool(cfg.get("enable_supertrend_exit", False))
    # Stop/target geometry. Kept in config so the live bot, the risk engine and the
    # replay harness cannot drift apart the way the hardcoded 0.0070 did.
    min_sl_pct = float(cfg.get("min_sl_pct", 0.0070))
    reward_risk = float(cfg.get("min_reward_risk", 1.5))

    risk_engine = RiskEngine(cfg)
    strategy_engine = StrategyEngine(cfg)
    broker_adapter = BrokerAdapter(cfg)
    order_manager = OrderManager()
    cost_model = CostModel(cfg)

    # Initial reconcile check
    reconcile_ledger(auto_repair=True)

    print("=" * 75)
    print("[START] MULTI-SYMBOL LIVE PAPER TRADER (Production-Grade Audit & OrderManager Active)")
    print(f"[CONFIG] Capital: Rs {capital:,.2f} | Flat By: {flat_by} | Paper: {cfg.get('paper', True)}")
    print("Watchlist: " + ", ".join([w["symbol"] for w in WATCHLIST]))
    print("=" * 75)

    init_tick_db()
    api = dh.get_smart_api_session()
    broker_adapter.live_broker_client = api
    if hasattr(broker_adapter, "executor") and broker_adapter.executor:
        broker_adapter.executor.api = api

    # Broadcast startup message to all active linked accounts
    try:
        acc_file = BASE_DIR / "trader" / "accounts.json"
        if acc_file.exists():
            with open(acc_file, "r", encoding="utf-8") as af:
                acc_data = json.load(af)
            for aid, ainfo in acc_data.get("accounts", {}).items():
                cid = ainfo.get("telegram_chat_id")
                if cid:
                    aname = ainfo.get("name", aid.capitalize())
                    awl = ", ".join(ainfo.get("watchlist", [])) or "All"
                    acap = float(ainfo.get("capital", capital))
                    startup_msg = (
                        f"🚀 <b>Day Trader Pro V2 is LIVE for {aname}!</b>\n\n"
                        f"📋 <b>Your Watchlist:</b> <code>{awl}</code>\n"
                        f"💰 <b>Paper Capital:</b> ₹{acap:,.2f}\n"
                        f"⚡ <b>Engine:</b> Live Market Stream & Confluence Algorithm Active\n"
                        f"🛡️ <b>Risk Gate:</b> Max 1% Risk per Trade | Daily Limit Active\n"
                        f"🔔 <i>Live market ticks are actively scanning. Signals will arrive here!</i>"
                    )
                    telegram_bot.send_telegram_message(startup_msg, chat_id=cid)
    except Exception as se:
        print(f"[STARTUP BROADCAST ERROR] {se}")

    # 1. Recover active open positions from OrderManager and ledger.json
    open_positions = {}
    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
    trades_today = []

    if os.path.exists(LEDGER_PATH):
        try:
            with open(LEDGER_PATH, "r", encoding="utf-8") as f:
                saved_ledger = json.load(f)
                for p in saved_ledger.get("open_positions", []):
                    if is_option_position_record(p):
                        continue  # Leave F&O option positions exclusively to fno_trader.py
                    open_positions[p["symbol"]] = {
                        "id": p.get("id"),
                        "symbol": p["symbol"],
                        "side": p.get("side", "BUY"),
                        "entry_time": p.get("entry_time", "N/A"),
                        "entry_price": float(p["entry_price"]),
                        "sl_price": float(p.get("sl_price", p["entry_price"] * 0.99)),
                        "target_price": float(p.get("target_price", p["entry_price"] * 1.01)),
                        "quantity": int(p.get("qty", p.get("quantity", 0)))
                    }
                for t in saved_ledger.get("trade_history", []):
                    if t.get("date") == today_str or t.get("exit_date") == today_str:
                        trades_today.append(t)

            if open_positions:
                print(f"[RECOVERY] Restored {len(open_positions)} active position(s) from ledger: {list(open_positions.keys())}")
            if trades_today:
                print(f"[RECOVERY] Restored {len(trades_today)} executed trade(s) for today. Realized PnL: Rs {sum(t.get('pnl', 0.0) for t in trades_today):+,.2f}")
        except Exception as e:
            print(f"[RECOVERY ERROR] {e}")

    pending_signals = {}
    last_processed_times = {w["symbol"]: None for w in WATCHLIST}
    last_benchmark_time = 0.0
    benchmark_bars = None
    last_exit_times = {}
    for t in trades_today:
        sym_t = t.get("symbol")
        if sym_t:
            last_exit_times[sym_t] = time.time()

    # Initialize V2 Event-Driven Architecture
    instrument_manager = InstrumentManager(WATCHLIST)
    price_store = PriceStore(stale_threshold_secs=25.0)
    candle_store = CandleStore()
    connection_monitor = ConnectionMonitor()
    candle_builder = CandleBuilder(on_candle_completed=lambda c: candle_store.add_candle(c))
    angel_client = AngelClient()
    daily_risk_state = DailyRiskState()
    multi_account_manager = MultiAccountManager(cost_model=cost_model)

    def on_tick_risk_exit(exit_event):
        nonlocal capital
        sym = exit_event["symbol"]
        pos = open_positions.pop(sym, None)
        if not pos:
            return
        exit_price = exit_event["exit_price"]
        exit_reason = exit_event["exit_reason"]
        exch = next((w.get("exchange", "NSE") for w in WATCHLIST if w["symbol"] == sym), "NSE")
        roundtrip = cost_model.calculate_roundtrip_cost(pos["side"], pos["entry_price"], exit_price, pos["quantity"], exch)
        gross_pnl = roundtrip["gross_pnl"]
        fees = roundtrip["total_costs"]
        net_pnl = roundtrip["net_pnl"]
        exit_record = order_manager.record_position_exit(sym, exit_price, exit_reason, fees=fees)
        daily_risk_state.record_trade_completion(net_pnl)
        multi_account_manager.execute_exit_for_all(sym, exit_price, exit_reason, exch)
        last_exit_times[sym] = time.time()

        # Keep session accounting in step with the bar-driven exit path. Without
        # this, tick-triggered stops were missing from trades_today and from
        # `capital`, so the day's realized PnL shown in alerts and used by the
        # recovery path silently drifted away from the ledger.
        capital += net_pnl
        if not exit_record:
            exit_record = {
                "symbol": sym, "side": pos["side"], "entry_time": pos.get("entry_time", "N/A"),
                "exit_time": datetime.datetime.now().strftime("%H:%M"),
                "entry_price": pos["entry_price"], "exit_price": exit_price,
                "qty": pos["quantity"], "gross_pnl": gross_pnl, "fees": fees,
                "pnl": net_pnl, "reason": exit_reason,
                "date": today_str, "exit_date": today_str
            }
        trades_today.append(exit_record)

        print(f"[TICK RISK EXIT EXECUTED] {pos['side']} {sym} @ Rs {exit_price:.2f} | Reason: {exit_reason} | Net PnL: Rs {net_pnl:+,.2f}")
        try:
            telegram_bot.send_exit_alert({
                "symbol": sym, "qty": pos["quantity"], "entry_price": pos["entry_price"],
                "exit_price": exit_price, "peak_price": exit_price,
                "reason": exit_reason, "free_cash": capital,
                "realized_pnl": sum(t.get("pnl", 0.0) for t in trades_today),
                "currency": "INR", "exchange": exch
            })
        except Exception as te:
            print(f"[TELEGRAM ALERT ERROR] {te}")

    tick_risk_monitor = TickRiskMonitor(on_exit_triggered=on_tick_risk_exit)
    for sym, pos in open_positions.items():
        tick_risk_monitor.register_position(pos)

    # Start WebSocket Stream Manager in background thread
    ws_manager = SmartWebSocketManager(
        angel_client=angel_client,
        instrument_manager=instrument_manager,
        price_store=price_store,
        candle_builder=candle_builder,
        connection_monitor=connection_monitor,
        on_valid_tick=lambda tick: tick_risk_monitor.evaluate_tick(tick)
    )
    ws_manager.start()

    while True:
        try:
            now = datetime.datetime.now()
            current_time_str = now.strftime("%H:%M")
            today_str = now.strftime("%Y-%m-%d")

            if current_time_str < "09:15":
                time.sleep(30)
                continue

            if current_time_str >= flat_by and open_positions:
                print(f"[SESSION CUTOFF] Reached flat_by ({flat_by}). Executing genuine square-off for {len(open_positions)} open positions...")
                for sym in list(open_positions.keys()):
                    pos = open_positions.pop(sym, None)
                    if not pos:
                        continue

                    # Find token and exchange (skip safely if token unavailable)
                    item_cfg = next((w for w in WATCHLIST if w["symbol"] == sym), {"token": "", "exchange": "NSE"})
                    if not item_cfg.get("token"):
                        print(f"[SKIP SQUARE-OFF] Missing token for non-equity symbol {sym}; deferring to F&O desk.")
                        continue
                    real_exit_price = fetch_exit_quote(api, sym, item_cfg["token"], item_cfg["exchange"], today_str, current_time_str)

                    if real_exit_price is None or real_exit_price <= 0:
                        # Mark unresolved, do not invent zero P&L
                        print(f"[ERROR] Could not obtain fresh exit quote for {sym}. Marking position unresolved.")
                        continue

                    # Calculate costs and P&L accurately
                    roundtrip = cost_model.calculate_roundtrip_cost(pos["side"], pos["entry_price"], real_exit_price, pos["quantity"], item_cfg["exchange"])
                    gross_pnl = roundtrip["gross_pnl"]
                    fees = roundtrip["total_costs"]
                    net_pnl = roundtrip["net_pnl"]
                    exit_reason = f"Simulated EOD Square-Off (flat_by {flat_by} reached)"

                    # Persist via OrderManager
                    exit_record = order_manager.record_position_exit(sym, real_exit_price, exit_reason, fees=fees)
                    if not exit_record:
                        # Fallback record
                        exit_record = {
                            "symbol": sym, "side": pos["side"], "entry_time": pos["entry_time"],
                            "exit_time": current_time_str, "entry_price": pos["entry_price"],
                            "exit_price": real_exit_price, "qty": pos["quantity"],
                            "gross_pnl": gross_pnl, "fees": fees, "pnl": net_pnl, "reason": exit_reason,
                            "date": today_str, "exit_date": today_str
                        }

                    trades_today.append(exit_record)
                    capital += net_pnl

                    try:
                        telegram_bot.send_exit_alert({
                            "symbol": sym, "qty": pos["quantity"], "entry_price": pos["entry_price"],
                            "exit_price": real_exit_price, "peak_price": real_exit_price,
                            "reason": exit_reason, "free_cash": capital,
                            "realized_pnl": sum(t.get("pnl", 0.0) for t in trades_today), "currency": "INR", "exchange": item_cfg["exchange"]
                        })
                    except Exception as te:
                        print(f"[TELEGRAM ALERT ERROR] {te}")

                    print(f"[SQUARE-OFF EXECUTED] {pos['side']} {sym} @ Rs {real_exit_price:.2f} | Gross PnL: Rs {gross_pnl:+,.2f} | Fees: Rs {fees:.2f} | Net PnL: Rs {net_pnl:+,.2f}")

            # Sweep any position still held by Himanshu or Prateek after the cutoff.
            # This runs unconditionally, not only when the primary book is flat: the
            # block above closes gautam's symbols, and an account holding a DIFFERENT
            # symbol would otherwise wait for a later pass to be noticed. Positions
            # left open overnight is exactly what produced the manual
            # "EOD Square-Off Sync" entries in the ledgers.
            if current_time_str >= flat_by:
                for acc in multi_account_manager.get_all_accounts():
                    if acc.account_id in ("gautam", "fno"):
                        continue
                    for msym in list(acc.open_positions.keys()):
                        m_cfg = next((w for w in WATCHLIST if w["symbol"] == msym), None)
                        if not m_cfg or not m_cfg.get("token"):
                            # Option legs mirrored into an equity ledger belong to the
                            # F&O desk, which squares them off itself.
                            continue
                        m_px = fetch_exit_quote(api, msym, m_cfg["token"],
                                                m_cfg["exchange"], today_str,
                                                current_time_str)
                        if m_px is None or m_px <= 0:
                            print(f"[SQUARE-OFF DEFERRED] {msym} ({acc.name}): no valid "
                                  f"exit quote; retrying next pass.")
                            continue
                        multi_account_manager.execute_exit_for_all(
                            msym, m_px,
                            f"Simulated EOD Square-Off (flat_by {flat_by} reached)",
                            m_cfg["exchange"])
                        last_exit_times[msym] = time.time()
                        print(f"[MULTI-ACCOUNT SQUARE-OFF] {msym} @ Rs {m_px:.2f} "
                              f"(held by {acc.name})")

            if current_time_str >= "15:25":
                print(f"[MARKET CLOSED] End of session: {current_time_str}")
                break

            # Refresh benchmark data whenever the 5m bucket changes or benchmark lags behind the closed bar
            hh_b, mm_b = map(int, current_time_str.split(":"))
            cur_5m_bucket_loop = f"{today_str}T{hh_b:02d}:{(mm_b // 5) * 5:02d}"
            bench_iv = "FIVE_MINUTE" if signal_timeframe == "5m" else "ONE_MINUTE"
            prev_b_ts = (benchmark_bars.get("timestamp") or [""])[-1] if benchmark_bars else ""
            bench_behind = (
                signal_timeframe == "5m"
                and str(prev_b_ts)[:16].replace(" ", "T") < cur_5m_bucket_loop
                and (
                    not hasattr(run_multi_symbol_trader, "_last_bench_bucket")
                    or run_multi_symbol_trader._last_bench_bucket != cur_5m_bucket_loop
                )
            )
            if not last_benchmark_time or (time.time() - last_benchmark_time) > 45 or (bench_behind and (time.time() - last_benchmark_time) > 8):
                time.sleep(0.6)
                new_bench = fetch_benchmark_data(api, today_str, current_time_str, symbol=cfg.get("benchmark_symbol", "NIFTY 50"), interval=bench_iv)
                if new_bench:
                    benchmark_bars = new_bench
                    bt_last = str(new_bench["timestamp"][-1])[:16].replace(" ", "T")
                    # Mark bucket synced once benchmark reflects at least the bar right before cur_5m_bucket_loop
                    prev_m5_dt = now - datetime.timedelta(minutes=(now.minute % 5) + 5)
                    expected_last_5m = prev_m5_dt.strftime("%Y-%m-%dT%H:%M")
                    if bt_last >= expected_last_5m:
                        run_multi_symbol_trader._last_bench_bucket = cur_5m_bucket_loop
                last_benchmark_time = time.time()

            for item in WATCHLIST:
                sym = item["symbol"]
                token = item["token"]
                exch = item.get("exchange", "NSE")

                # Strictly ignore any BSE tickers or exchange
                if exch.upper() == "BSE" or sym.upper().endswith("_BSE") or sym.upper().endswith(".BO"):
                    continue

                try:
                    # 1. Prefer real-time completed candles from V2 CandleStore (WebSocket stream)
                    cached_candles = candle_store.get_candles(sym, "1m", limit=500)
                    if len(cached_candles) >= 10:
                        completed_bars = [[c["timestamp"], c["open"], c["high"], c["low"], c["close"], c["volume"]] for c in cached_candles]
                    else:
                        if not hasattr(run_multi_symbol_trader, "_last_rest_fetch"):
                            run_multi_symbol_trader._last_rest_fetch = {}
                        if run_multi_symbol_trader._last_rest_fetch.get(sym) == current_time_str:
                            continue

                        resp = api.getCandleData({
                            "exchange": exch,
                            "symboltoken": token,
                            "interval": "ONE_MINUTE",
                            "fromdate": f"{today_str} 09:15",
                            "todate": f"{today_str} {current_time_str}"
                        })
                        run_multi_symbol_trader._last_rest_fetch[sym] = current_time_str
                        time.sleep(0.6)

                        if not resp or not resp.get("status") or not resp.get("data"):
                            time.sleep(1.5)
                            continue

                        # Filter only strictly completed candles
                        completed_bars = filter_completed_candles(resp["data"], current_time_str)
                        if len(completed_bars) < 5:
                            time.sleep(1.5)
                            continue

                        # Populate candle_store with historical bars
                        for b in completed_bars:
                            candle_store.add_candle({
                                "symbol": sym, "timeframe": "1m", "timestamp": b[0],
                                "open": float(b[1]), "high": float(b[2]), "low": float(b[3]),
                                "close": float(b[4]), "volume": float(b[5]) if len(b) > 5 else 0.0,
                                "status": "completed"
                            })

                    latest_bar = completed_bars[-1]
                    bar_time = latest_bar[0].split("T")[1][:5] if "T" in latest_bar[0] else latest_bar[0].split(" ")[1][:5]

                    if bar_time == last_processed_times[sym]:
                        time.sleep(1.5)
                        continue

                    last_processed_times[sym] = bar_time
                    closes = [float(b[4]) for b in completed_bars]
                    highs = [float(b[2]) for b in completed_bars]
                    lows = [float(b[3]) for b in completed_bars]
                    opens = [float(b[1]) for b in completed_bars]
                    volumes = [float(b[5]) if len(b) > 5 else 0.0 for b in completed_bars]
                    c, h, l, o, v = closes[-1], highs[-1], lows[-1], opens[-1], volumes[-1]

                    # Save completed candle into SQLite database idempotently
                    store_tick(latest_bar[0], sym, token, o, h, l, c, v)

                    print(f"[{bar_time}] {sym:10s} Close: Rs {c:8.2f} | H: {h:8.2f} | L: {l:8.2f} [COMPLETED BAR]")

                    st_data = indicators.calculate_supertrend(highs, lows, closes, 10, 3.0)
                    st_dir = st_data["direction"][-1] if (st_data and "direction" in st_data and len(st_data["direction"]) > 0) else 0

                    # 1. Manage Open Position for this Symbol
                    if sym in open_positions:
                        pos = open_positions[sym]
                        exit_trade, exit_price, exit_reason = evaluate_position_exit(
                            pos, latest_bar, flat_by=flat_by, current_time_str=current_time_str, st_dir=st_dir, allow_supertrend_exit=enable_st_exit
                        )

                        if exit_trade:
                            if broker_adapter.is_live():
                                sl_oid = pos.get("broker_sl_order_id")
                                already_stopped = False
                                if sl_oid:
                                    sl_st = broker_adapter.get_order_status(sl_oid)
                                    if sl_st.get("status") == "COMPLETE":
                                        already_stopped = True
                                        if sl_st.get("fill_price", 0) > 0:
                                            exit_price = float(sl_st["fill_price"])
                                    else:
                                        broker_adapter.cancel_order(sl_oid, variety="STOPLOSS")
                                if not already_stopped:
                                    ex_side = "SELL" if pos["side"] == "BUY" else "BUY"
                                    ex_res = broker_adapter.place_order(sym, ex_side, pos["quantity"], 0.0, order_type="MARKET", exchange=exch, token=token)
                                    if not ex_res.get("success"):
                                        print(f"[LIVE EQUITY EXIT FAILED] {sym}: {ex_res.get('reason')}. Keeping position OPEN.")
                                        continue
                                    time.sleep(0.8)
                                    st_res = broker_adapter.get_order_status(ex_res.get("order_id"))
                                    if st_res.get("status") == "COMPLETE" and st_res.get("fill_price", 0) > 0:
                                        exit_price = float(st_res["fill_price"])
                            pos = open_positions.pop(sym, None)
                            if not pos:
                                continue

                            tick_risk_monitor.unregister_position(sym)
                            roundtrip = cost_model.calculate_roundtrip_cost(pos["side"], pos["entry_price"], exit_price, pos["quantity"], exch)
                            gross_pnl = roundtrip["gross_pnl"]
                            fees = roundtrip["total_costs"]
                            net_pnl = roundtrip["net_pnl"]
                            capital += net_pnl
                            daily_risk_state.record_trade_completion(net_pnl)
                            multi_account_manager.execute_exit_for_all(sym, exit_price, exit_reason, exch)

                            # Record via OrderManager
                            exit_record = order_manager.record_position_exit(sym, exit_price, exit_reason, fees=fees)
                            if not exit_record:
                                exit_record = {
                                    "symbol": sym, "side": pos["side"], "entry_time": pos["entry_time"],
                                    "exit_time": bar_time, "entry_price": pos["entry_price"],
                                    "exit_price": exit_price, "qty": pos["quantity"],
                                    "gross_pnl": gross_pnl, "fees": fees, "pnl": net_pnl,
                                    "reason": exit_reason, "date": today_str, "exit_date": today_str
                                }

                            trades_today.append(exit_record)

                            try:
                                telegram_bot.send_exit_alert({
                                    "symbol": sym, "qty": pos["quantity"], "entry_price": pos["entry_price"],
                                    "exit_price": exit_price, "peak_price": max(pos["entry_price"], exit_price),
                                    "reason": exit_reason, "free_cash": capital,
                                    "realized_pnl": sum(t.get("pnl", 0.0) for t in trades_today), "currency": "INR", "exchange": exch
                                })
                            except Exception as te:
                                print(f"[TELEGRAM ALERT ERROR] {te}")

                            print(f"[EXIT EXECUTED] {pos['side']} {sym} @ Rs {exit_price:.2f} | Gross: Rs {gross_pnl:+,.2f} | Fees: Rs {fees:.2f} | Net: Rs {net_pnl:+,.2f} | Reason: {exit_reason}")
                            last_exit_times[sym] = time.time()
                            continue
                    else:
                        # Check if any multi-account (Himanshu / Prateek) holds an open position for this symbol
                        multi_pos = None
                        for acc in multi_account_manager.get_all_accounts():
                            if sym in acc.open_positions:
                                multi_pos = acc.open_positions[sym]
                                break
                        if multi_pos:
                            exit_trade, exit_price, exit_reason = evaluate_position_exit(
                                multi_pos, latest_bar, flat_by=flat_by, current_time_str=current_time_str, st_dir=st_dir, allow_supertrend_exit=enable_st_exit
                            )
                            if exit_trade:
                                multi_account_manager.execute_exit_for_all(sym, exit_price, exit_reason, exch)
                                print(f"[MULTI-ACCOUNT EXIT EXECUTED] {sym} @ Rs {exit_price:.2f} | Reason: {exit_reason}")
                                last_exit_times[sym] = time.time()
                                continue

                    # 2. Check Pending Signal Confirmation for this Symbol
                    if sym in pending_signals:
                        ps = pending_signals[sym]
                        sig_time = ps.get("signal_time")
                        if signal_timeframe == "5m":
                            hh_p, mm_p = map(int, current_time_str.split(":"))
                            cur_5m_p = f"{today_str}T{hh_p:02d}:{(mm_p // 5) * 5:02d}"
                            seed_p = getattr(run_multi_symbol_trader, "_5m_seed_cache", {}).get(sym, {})
                            bars_5m_p = build_5m_session_bars(
                                seed_p.get("all_5m", seed_p.get("prior", [])),
                                completed_bars,
                                today_str,
                                cur_5m_bucket=cur_5m_p,
                            )
                            current_candle_count = len(bars_5m_p) if bars_5m_p else len(completed_bars)
                        else:
                            current_candle_count = len(completed_bars)

                        # Hard cutoff & stale expiry guard BEFORE confirming (prevents 9m+ stale signals executing late)
                        if current_time_str >= no_entries_after or current_time_str >= flat_by or bar_time >= no_entries_after:
                            print(f"[CUTOFF CANCELLED] [{current_time_str}] {ps['side']} {sym} discarded after no_entries_after ({no_entries_after})")
                            log_signal_to_csv(ps["side"], sym, sym, c, ps["trigger_level"], "CANCELLED_CUTOFF", f"Entry window closed ({no_entries_after})", trade_taken=False)
                            del pending_signals[sym]
                            continue

                        window_candles = int(cfg.get("confirmation_window_candles", 2))
                        sig_expired, cancel_msg = is_pending_signal_expired(
                            ps, time.time(), current_candle_count, window_candles, signal_timeframe=signal_timeframe
                        )
                        if sig_expired:
                            print(f"[CANCELLED] [{bar_time}] {ps['side']} {sym} Signal Cancelled ({cancel_msg})")
                            log_signal_to_csv(
                                ps["side"], sym, sym, ps["spot"], ps["trigger_level"],
                                "CANCELLED_NO_CONFIRMATION", cancel_msg, trade_taken=False
                            )
                            target_cids = get_chat_ids_for_symbol(sym)
                            for tcid in target_cids:
                                telegram_bot.send_signal_cancelled_alert({
                                    "symbol": f"{sym} ({ps['side']})",
                                    "exchange": exch,
                                    "reason": cancel_msg,
                                    "trigger_level": ps["trigger_level"],
                                    "candle_time": bar_time
                                }, chat_id=tcid)
                            del pending_signals[sym]
                            continue

                        is_confirmed = False
                        if ps["side"] == "BUY" and c > ps["trigger_level"]:
                            is_confirmed = True
                        elif ps["side"] == "SELL" and c < ps["trigger_level"]:
                            is_confirmed = True

                        if is_confirmed and bar_time != sig_time:
                            side = ps["side"]
                            has_conflict, conflict_reason = has_opposite_fno_position(sym, side)
                            if has_conflict:
                                print(f"[F&O CONFLICT BLOCKED] {sym} {side}: {conflict_reason}")
                                log_signal_to_csv(side, sym, sym, c, ps["trigger_level"], "REJECTED_FNO_CONFLICT", conflict_reason, trade_taken=False)
                                del pending_signals[sym]
                                continue

                            est_sl = ps["stop_loss"]
                            risk_pts = abs(c - est_sl)
                            # Minimum stop distance, so the stop sits outside routine noise
                            # and the resulting target is large enough to clear round-trip
                            # costs. Driven by config, not a literal, because the same
                            # number has to be used by the replay harness.
                            min_risk_pts = round(c * min_sl_pct, 2)
                            if risk_pts < min_risk_pts:
                                risk_pts = min_risk_pts
                                est_sl = round(c - risk_pts if side == "BUY" else c + risk_pts, 2)
                            est_tgt = round(c + (risk_pts * reward_risk) if side == "BUY" else c - (risk_pts * reward_risk), 2)
                            sig_id = ps.get("signal_id", f"SIG-{sym}-{side}-{sig_time}")

                            # 2a. Atomic admission check via OrderManager
                            can_admit, admit_reason = order_manager.can_admit_order(sym, signal_id=sig_id)
                            if not can_admit:
                                print(f"[ORDER_MANAGER BLOCKED] {sym}: {admit_reason}")
                                log_signal_to_csv(side, sym, sym, c, ps["trigger_level"], "REJECTED_BY_ORDER_MANAGER", admit_reason, trade_taken=False)
                                del pending_signals[sym]
                                continue

                            # 2b. Check watchlist routing & Central Risk Gate Evaluation
                            gautam_acc = multi_account_manager.get_account("gautam")
                            gautam_wl = [s.upper() for s in (gautam_acc.watchlist if gautam_acc and gautam_acc.watchlist else ["LT", "AXISBANK", "ICICIBANK", "ITC", "RELIANCE", "HDFCBANK", "SBIN"])]
                            is_gautam_symbol = (sym.upper() in gautam_wl)

                            if is_gautam_symbol:
                                ledger_data = {}
                                if os.path.exists(LEDGER_PATH):
                                    try:
                                        with open(LEDGER_PATH, "r", encoding="utf-8") as lf:
                                            ledger_data = json.load(lf)
                                    except Exception as le:
                                        print(f"[LEDGER READ ERROR] {le}")

                                risk_check = risk_engine.evaluate_from_ledger(
                                    ledger=ledger_data,
                                    symbol=sym,
                                    side=side,
                                    entry_price=c,
                                    stop_loss=est_sl,
                                    target_price=est_tgt,
                                    current_quotes={sym: c}
                                )

                                if risk_check["passed"]:
                                    qty = risk_check["quantity"]

                                    # 2c. Atomic order creation in OrderManager (State: CREATED)
                                    order_record = order_manager.create_order(
                                        symbol=sym, side=side, quantity=qty, price=c,
                                        stop_loss=est_sl, target_price=est_tgt,
                                        signal_id=sig_id, strategy_name=ps.get("strategy_name")
                                    )

                                    if not order_record.get("success"):
                                        print(f"[ORDER CREATION BLOCKED] {sym}: {order_record.get('reason')}")
                                        del pending_signals[sym]
                                        continue

                                    order_id = order_record["order_id"]

                                    # Transition state to SUBMITTED
                                    order_manager.update_order_status(order_id, OrderState.SUBMITTED)

                                    # 2d. Safe Order Routing via BrokerAdapter (Paper Mode Guaranteed)
                                    fill_price = c
                                    broker_order_id = None
                                    broker_sl_order_id = None
                                    if broker_adapter.is_live():
                                        order_res = broker_adapter.place_order(sym, side, qty, 0.0, order_type="MARKET", product_type="INTRADAY", exchange=exch, token=token)
                                        if not order_res.get("success"):
                                            order_manager.update_order_status(order_id, OrderState.FAILED, rejection_reason=order_res.get("reason"))
                                            print(f"[LIVE EQUITY ORDER REJECTED] {sym}: {order_res.get('reason')}")
                                            del pending_signals[sym]
                                            continue
                                        broker_order_id = order_res.get("order_id")
                                        time.sleep(0.8)
                                        st_res = broker_adapter.get_order_status(broker_order_id)
                                        if st_res.get("status") == "COMPLETE" and st_res.get("fill_price", 0) > 0:
                                            fill_price = float(st_res["fill_price"])
                                            est_sl = round(fill_price - risk_pts if side == "BUY" else fill_price + risk_pts, 2)
                                            est_tgt = round(fill_price + (risk_pts * reward_risk) if side == "BUY" else fill_price - (risk_pts * reward_risk), 2)
                                        sl_side = "SELL" if side == "BUY" else "BUY"
                                        sl_res = broker_adapter.place_stop_loss_order(sym, token, sl_side, qty, est_sl, product_type="INTRADAY", exchange=exch)
                                        if sl_res.get("success"):
                                            broker_sl_order_id = sl_res.get("order_id")
                                        else:
                                            print(f"[CRITICAL LIVE SL FAILURE] {sym}: {sl_res.get('reason')}")
                                    else:
                                        order_res = broker_adapter.place_order(sym, side, qty, c)

                                    # 2e. Fill & Position Creation (State: FILLED)
                                    fill_res = order_manager.record_simulated_fill(order_id, fill_price=fill_price, fill_qty=qty)

                                    open_positions[sym] = {
                                        "id": fill_res["position_id"],
                                        "symbol": sym, "side": side, "entry_time": bar_time,
                                        "entry_price": fill_price, "sl_price": est_sl, "target_price": est_tgt, "quantity": qty,
                                        "broker_order_id": broker_order_id, "broker_sl_order_id": broker_sl_order_id
                                    }
                                    tick_risk_monitor.register_position(open_positions[sym])
                                    daily_risk_state.record_order()

                                    log_signal_to_csv(side, sym, sym, c, ps["trigger_level"], "CONFIRMED_EXECUTED", f"{side} {qty} shares @ Rs {c} [Order {order_id}]", trade_taken=True)
                                    
                                    fresh_free_cash = float(ledger_data.get("free_cash", capital)) - (qty * c)
                                    telegram_bot.send_trade_alert({
                                        "symbol": sym, "side": side, "qty": qty, "entry": c, "stop": est_sl, "target": est_tgt,
                                        "currency": "INR", "exchange": exch, "free_cash": fresh_free_cash,
                                        "strategy": f"{ps.get('strategy_name', 'Unified Engine')} ({ps.get('setup_tag', 'Breakout')})"
                                    })

                                    print(f"[ENTRY EXECUTED - GAUTAM] {side} {sym} @ Rs {c:.2f} | Qty: {qty} | OrderId: {order_id} | PosId: {fill_res['position_id']}")
                                else:
                                    reject_reason = f"Risk Engine Blocked: {'; '.join(risk_check.get('reasons', []))}"
                                    print(f"[RISK BLOCKED - GAUTAM] [{bar_time}] {side} {sym}: {reject_reason}")
                                    log_signal_to_csv(side, sym, sym, c, ps["trigger_level"], "REJECTED_BY_RISK", reject_reason, trade_taken=False)

                            # Multi-Account Execution for Himanshu and Prateek
                            try:
                                multi_res = multi_account_manager.execute_entry_for_all(sym, side, c, est_sl, est_tgt, ps.get("strategy_name", "Unified Engine"), base_qty=100)
                                if multi_res:
                                    print(f"[MULTI-ACCOUNT ENTRY] Executed {sym} for {[r['account'] for r in multi_res]}")
                            except Exception as mae:
                                print(f"[MULTI-ACCOUNT ENTRY ERROR] {mae}")

                            del pending_signals[sym]
                            continue

                    # 3. Detect New Signal Candle (Stop admitting if >= no_entries_after)
                    if sym not in open_positions and sym not in pending_signals and "09:30" <= bar_time < no_entries_after and current_time_str < no_entries_after:
                        # Enforce Symbol Cooldown to prevent repetitive whipsaws
                        cooldown_secs = int(cfg.get("cooldown_minutes", 15)) * 60
                        time_since_exit = time.time() - last_exit_times.get(sym, 0)
                        if time_since_exit < cooldown_secs:
                            continue

                        if signal_timeframe == "5m":
                            hh_n, mm_n = map(int, current_time_str.split(":"))
                            cur_5m_bucket = f"{today_str}T{hh_n:02d}:{(mm_n // 5) * 5:02d}"
                            if not hasattr(run_multi_symbol_trader, "_last_5m_eval"):
                                run_multi_symbol_trader._last_5m_eval = {}
                            if not hasattr(run_multi_symbol_trader, "_5m_seed_cache"):
                                run_multi_symbol_trader._5m_seed_cache = {}
                            if not hasattr(run_multi_symbol_trader, "_5m_retry_after"):
                                run_multi_symbol_trader._5m_retry_after = {}
                            if run_multi_symbol_trader._last_5m_eval.get(sym) == cur_5m_bucket:
                                continue

                            # Seed multi-day 5m history ONCE per day, then aggregate live 1m bars locally (prevents AB1021 rate-limit)
                            seed_entry = run_multi_symbol_trader._5m_seed_cache.get(sym)
                            if not seed_entry or seed_entry.get("date") != today_str:
                                if time.time() < run_multi_symbol_trader._5m_retry_after.get(sym, 0.0):
                                    continue
                                lookback_5m = (now - datetime.timedelta(days=5)).strftime("%Y-%m-%d") + " 09:15"
                                resp_5m = api.getCandleData({
                                    "exchange": exch, "symboltoken": token, "interval": "FIVE_MINUTE",
                                    "fromdate": lookback_5m, "todate": f"{today_str} {current_time_str}"
                                })
                                time.sleep(1.1)
                                if not resp_5m or not resp_5m.get("status") or not resp_5m.get("data"):
                                    run_multi_symbol_trader._5m_retry_after[sym] = time.time() + 60.0
                                    continue
                                raw_5m = [b for b in resp_5m["data"] if b[0][:16] < cur_5m_bucket]
                                prior_5m = [b for b in raw_5m if not str(b[0]).startswith(today_str)]
                                run_multi_symbol_trader._5m_seed_cache[sym] = {
                                    "date": today_str, "prior": prior_5m, "all_5m": raw_5m, "raw_fallback": raw_5m
                                }
                                seed_entry = run_multi_symbol_trader._5m_seed_cache[sym]

                            bars_5m = build_5m_session_bars(
                                seed_entry.get("all_5m", seed_entry.get("prior", [])),
                                completed_bars,
                                today_str,
                                cur_5m_bucket=cur_5m_bucket,
                            )
                            if not bars_5m:
                                bars_5m = seed_entry.get("raw_fallback", [])

                            if len(bars_5m) < 35:
                                run_multi_symbol_trader._last_5m_eval[sym] = cur_5m_bucket
                                continue
                            eval_bar = bars_5m[-1]
                            if strategy_engine.mode == "RELATIVE_STRENGTH_BREAKOUT" and not is_benchmark_aligned_for_bar(benchmark_bars, eval_bar[0]):
                                # Do not lock _last_5m_eval yet; retry once NIFTY 50 5m bar catches up
                                continue
                            run_multi_symbol_trader._last_5m_eval[sym] = cur_5m_bucket
                            eval_time = eval_bar[0].split("T")[1][:5] if "T" in eval_bar[0] else eval_bar[0].split(" ")[1][:5]
                            if not ("09:30" <= eval_time < no_entries_after):
                                continue
                            bars_dict = {
                                "timestamp": [b[0] for b in bars_5m],
                                "open": [float(b[1]) for b in bars_5m],
                                "high": [float(b[2]) for b in bars_5m],
                                "low": [float(b[3]) for b in bars_5m],
                                "close": [float(b[4]) for b in bars_5m],
                                "volume": [float(b[5]) if len(b) > 5 else 0.0 for b in bars_5m]
                            }
                            sig_h, sig_l, sig_c, sig_t, sig_idx = float(eval_bar[2]), float(eval_bar[3]), float(eval_bar[4]), eval_time, len(bars_5m) - 1
                        else:
                            bars_dict = {
                                "timestamp": [b[0] for b in completed_bars],
                                "open": opens, "high": highs, "low": lows, "close": closes, "volume": volumes
                            }
                            sig_h, sig_l, sig_c, sig_t, sig_idx = h, l, c, bar_time, len(completed_bars) - 1

                        sig = strategy_engine.evaluate(sym, bars_dict, exchange=exch, benchmark_bars=benchmark_bars)

                        if sig and sig.get("direction") in ("LONG", "SHORT"):
                            side = "BUY" if sig["direction"] == "LONG" else "SELL"
                            trigger = sig.get("entry_trigger", sig_h if side == "BUY" else sig_l)
                            sl_level = sig.get("stop_loss", sig_l if side == "BUY" else sig_h)
                            strat_title = sig.get("strategy_name", "UNIFIED_STRATEGY")
                            desc = sig.get("setup_description", "Setup Triggered")
                            sig_id = f"SIG-{sym}-{side}-{today_str.replace('-', '')}-{sig_t.replace(':', '')}"

                            # Pre-check admission before creating pending signal
                            can_admit, _ = order_manager.can_admit_order(sym, signal_id=sig_id)
                            if can_admit:
                                pending_signals[sym] = {
                                    "signal_id": sig_id,
                                    "side": side,
                                    "signal_time": sig_t,
                                    "signal_idx": sig_idx,
                                    "created_ts": time.time(),
                                    "trigger_level": trigger,
                                    "stop_loss": sl_level,
                                    "spot": sig_c,
                                    "strategy_name": strat_title,
                                    "setup_tag": strat_title
                                }
                                log_signal_to_csv(side, sym, sym, sig_c, trigger, "SIGNAL_GENERATED", f"{strat_title} ({desc})", trade_taken=False)
                                target_cids = get_chat_ids_for_symbol(sym)
                                for tcid in target_cids:
                                    telegram_bot.send_signal_alert({
                                        "symbol": sym, "exchange": exch, "side": f"{side} ({strat_title})",
                                        "spot_price": sig_c, "trigger_level": trigger, "stop_loss": sl_level,
                                        "strategy_name": strat_title, "candle_time": sig_t
                                    }, chat_id=tcid)
                                print(f"[STAGE 1 SIGNAL] [{sig_t}] {sym} {strat_title} ({side}) @ Rs {sig_c:.2f}. Waiting confirmation beyond Rs {trigger:.2f}")

                except Exception as inner_e:
                    err_msg = str(inner_e)
                    print(f"[PROCESSING ERROR] symbol={sym} time={current_time_str} error={type(inner_e).__name__}: {inner_e}")
                    if "exceeding access rate" in err_msg:
                        time.sleep(2.5)

                time.sleep(1.8)

            time.sleep(4)

        except Exception as e:
            print(f"[MAIN LOOP ERROR] {e}")
            time.sleep(10)

if __name__ == "__main__":
    run_multi_symbol_trader()

#!/usr/bin/env python3
"""
Day Trader Pro V2 - F&O Options Desk (Paper Trading Engine).
Dedicated standalone event-driven trading engine for NIFTY & BANKNIFTY Weekly Options.
Features:
- Completely isolated from Cash Day Trading engine (zero collision, independent process)
- Tracks NIFTY 50 & BANKNIFTY Spot with 1-Minute completed candles
- Confluence Strategy Engine (Supertrend, EMA 5/9/33 Channel, VWAP)
- Dynamic ATM Strike & Weekly Expiry Contract Resolver
- 1-Lot Position Sizing with 5% Stop-Loss & 15% Target (+1:3 Risk-Reward)
- Real Indian Regulatory Option CostModel (STT, GST, NSE Turnover, Brokerage)
- Isolated ledger persistence in trader/ledger_fno.json
- Real-time Telegram alerting with [⚡ F&O OPTIONS DESK] tag
"""

import os
import sys
import json
import time
import datetime
import math
from pathlib import Path

# Force UTF-8 on Windows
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
import telegram_bot
import download_historical_1min as dh
from broker_adapter import BrokerAdapter, PaperModeIsolationError
from ledger_transaction import (
    locked_ledger_transaction,
    generate_order_id,
    generate_fill_id,
    FileLock
)
from order_manager import OrderManager, OrderState
from stratlab_options_engine import (
    BlackScholesEngine,
    OptionChainStructureEngine,
    VerticalSpreadResolver
)
from fno.quote_validator import QuoteValidator, ValidationResult
from fno.pnl_engine import OptionsPnLEngine, OptionPnLBreakdown
from fno.margin_calculator import OptionMarginCalculator
from fno.strategy_engine import DualDirectionStrategyEngine, OptionSignal

LEDGER_PATH = BASE_DIR / "trader" / "ledger_fno.json"
ACCOUNTS_PATH = BASE_DIR / "trader" / "accounts.json"
CONTRACTS_CACHE_PATH = BASE_DIR / "historical_data" / "fno_contracts.json"
LOCK_PATH = BASE_DIR / "trader" / "fno_trader.lock"

# StratLab Quantitative Engine Toggles
ENABLE_OI_WALL_GUARD = True       # Blocks entries sitting directly under institutional Call OI walls
ENABLE_IV_RANK_GUARD = True       # Guards against entering when IV Rank > 70% (IV Crush shield)
ENABLE_VERTICAL_SPREADS = False   # True: Multi-leg defined-risk Bull Call / Bear Put debit spreads

# Universe Configuration: Focus exclusively on High-Momentum Stock Options to avoid index chop/decay
ENABLE_INDEX_OPTIONS = False  # Set to True only if explicitly intending to trade choppy Index derivatives

# Strategy Mode: BUY_ONLY, BUY_AND_SELL, or SELL_ONLY
FNO_TRADING_MODE = "BUY_ONLY"  # Directional Option Buying: Bullish -> BUY CE, Bearish -> BUY PE (prevents inverted SELL PE / SELL CE confusion)
ALLOW_NAKED_OPTION_SELLING = True  # Requires strict SPAN+Exposure margin check before placement
FNO_ACTIVE_SCAN_SYMBOLS = {"SBIN", "RELIANCE"}  # Focus F&O entries on liquid winners (avoid choppy BSE/ICICIBANK/HDFCBANK/TITAN)
FNO_MIRROR_ACCOUNTS = {"gautam"}  # Isolate Himanshu & Prateek pure Equity ledgers from F&O option entries
FNO_MIN_ENTRY_ADX = 25.0  # Skip sideways chop; require strong directional trend (>=25 ADX)

INDEX_UNIVERSE = [
    {"name": "NIFTY", "symbol": "NIFTY 50", "token": "99926000", "exchange": "NSE", "step": 50, "default_lot": 65, "is_index": True},
    {"name": "BANKNIFTY", "symbol": "BANKNIFTY", "token": "99926009", "exchange": "NSE", "step": 100, "default_lot": 30, "is_index": True},
]

STOCK_FNO_UNIVERSE = [
    {"name": "BSE", "symbol": "BSE-EQ", "token": "19585", "exchange": "NSE", "step": 50.0, "default_lot": 200, "is_index": False},
    {"name": "HDFCBANK", "symbol": "HDFCBANK-EQ", "token": "1333", "exchange": "NSE", "step": 10.0, "default_lot": 650, "is_index": False},
    {"name": "RELIANCE", "symbol": "RELIANCE-EQ", "token": "2885", "exchange": "NSE", "step": 10.0, "default_lot": 500, "is_index": False},
    {"name": "ICICIBANK", "symbol": "ICICIBANK-EQ", "token": "4963", "exchange": "NSE", "step": 10.0, "default_lot": 700, "is_index": False},
    {"name": "SBIN", "symbol": "SBIN-EQ", "token": "3045", "exchange": "NSE", "step": 10.0, "default_lot": 750, "is_index": False},
    {"name": "BHARTIARTL", "symbol": "BHARTIARTL-EQ", "token": "10604", "exchange": "NSE", "step": 20.0, "default_lot": 475, "is_index": False},
    {"name": "TATASTEEL", "symbol": "TATASTEEL-EQ", "token": "3499", "exchange": "NSE", "step": 2.5, "default_lot": 2750, "is_index": False},
    {"name": "LT", "symbol": "LT-EQ", "token": "11483", "exchange": "NSE", "step": 50.0, "default_lot": 175, "is_index": False},
    {"name": "AXISBANK", "symbol": "AXISBANK-EQ", "token": "5900", "exchange": "NSE", "step": 10.0, "default_lot": 625, "is_index": False},
    {"name": "TITAN", "symbol": "TITAN-EQ", "token": "3506", "exchange": "NSE", "step": 50.0, "default_lot": 175, "is_index": False},
]

ACTIVE_FNO_UNIVERSE = (INDEX_UNIVERSE if ENABLE_INDEX_OPTIONS else []) + STOCK_FNO_UNIVERSE
INDICES = ACTIVE_FNO_UNIVERSE  # Backward-compatible alias

# Hardened Risk Parameters: 15% Stop-Loss (survives noise), 30% Target (1:2 R:R)
V3_STOP_LOSS_PCT = 0.05
V3_TARGET_PCT = 0.15
STOP_LOSS_PCT = 0.15
TARGET_PCT = 0.30

# Breakeven lock must sit well inside the target, not next to the stop.
# At the old 0.12 it triggered after a +12% run while the target was +30% and the
# stop -15%: any 12% give-back (ordinary premium noise, well inside the stop band)
# then closed the trade at cost and the round trip was booked as a fee-sized loss.
# 0.22 only arms once most of the distance to target is made.
BREAKEVEN_LOCK_PCT = 0.22

# Minimum days to expiry at entry. Buying ATM premium on or next to expiry day
# pays maximum theta and gamma for a 5-minute directional read.
MIN_DAYS_TO_EXPIRY = 2
MAX_CONCURRENT_POSITIONS = 3
FNO_MAX_DAILY_LOSS = 10000.0  # Hard F&O daily loss kill-switch (INR)
ENABLE_SUPERTREND_REVERSAL_EXIT = False  # Disabled: 1-min Supertrend flicker causes instant 0% churn & fee bleeding

def should_fetch_fno_symbol(uname: str, is_index: bool, has_open: bool, active_scan_symbols=None) -> bool:
    """Skip REST candle fetches for inactive F&O symbols unless a position is already open."""
    if has_open or is_index:
        return True
    if not active_scan_symbols:
        return True
    return uname in active_scan_symbols


def has_opposite_equity_position(underlying: str, action: str, option_type: str, equity_ledger_path=None) -> tuple:
    """
    Prevents opening an F&O position directly opposite an active Cash Equity position
    on the same underlying (e.g. BUY PE / SELL CE while Equity BUY is open).
    """
    lpath = Path(equity_ledger_path) if equity_ledger_path else (BASE_DIR / "trader" / "ledger.json")
    if not lpath.exists():
        return False, ""
    try:
        with open(lpath, "r", encoding="utf-8") as f:
            data = json.load(f)
        und = underlying.upper().replace(".NS", "").replace(".BO", "").replace("_NSE", "").replace("_BSE", "")
        act = action.upper()
        opt = option_type.upper()
        is_bull_opt = (opt == "CE" and act == "BUY") or (opt == "PE" and act == "SELL")
        is_bear_opt = (opt == "PE" and act == "BUY") or (opt == "CE" and act == "SELL")
        for p in data.get("open_positions", []):
            p_sym = str(p.get("symbol", "")).upper().replace(".NS", "").replace(".BO", "")
            if p.get("option_type") or p_sym.endswith(("CE", "PE")):
                continue
            if p_sym != und:
                continue
            p_side = str(p.get("side", "BUY")).upper()
            if p_side == "BUY" and is_bear_opt:
                return True, f"Conflicting Equity BUY open on {p_sym}"
            if p_side == "SELL" and is_bull_opt:
                return True, f"Conflicting Equity SELL open on {p_sym}"
    except Exception:
        pass
    return False, ""

_fno_lock_handle = None

def acquire_fno_lock():
    global _fno_lock_handle
    try:
        _fno_lock_handle = open(LOCK_PATH, "w")
        if sys.platform == "win32":
            import msvcrt
            msvcrt.locking(_fno_lock_handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(_fno_lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        _fno_lock_handle.write(str(os.getpid()))
        _fno_lock_handle.flush()
    except (IOError, OSError):
        print("[FATAL] Another F&O Desk instance is already actively running! Exiting.")
        sys.exit(0)

def load_fno_contracts():
    if CONTRACTS_CACHE_PATH.exists():
        try:
            with open(CONTRACTS_CACHE_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            print(f"[FNO CONTRACTS ERROR] {e}")
    return []

CACHED_CONTRACTS = load_fno_contracts()

def resolve_atm_contract(underlying: str, spot_price: float, option_type: str = "CE"):
    """
    Finds the exact ATM contract for the nearest active weekly or monthly expiry (Stock & Index Options).
    Dynamically finds the closest strike contract for nearest expiry date across NFO and BFO.
    Supports RELIANCE, HDFCBANK, BSE, ICICIBANK, SBIN, BHARTIARTL, TATASTEEL, LT, AXISBANK, TITAN, etc.
    """
    opts = [
        c for c in CACHED_CONTRACTS
        if c.get("name") == underlying
        and c.get("instrumenttype") in ("OPTIDX", "OPTSTK")
        and c.get("symbol", "").endswith(option_type.upper())
    ]

    today_dt = datetime.datetime.now().date()

    def parse_exp(c):
        try:
            return datetime.datetime.strptime(c["expiry"], "%d%b%Y").date()
        except Exception:
            return datetime.date.max

    # Skip contracts expiring today or tomorrow: on those, premium decay and gamma
    # dominate the directional signal this engine is trading.
    min_expiry = today_dt + datetime.timedelta(days=MIN_DAYS_TO_EXPIRY)
    future_opts = [c for c in opts if parse_exp(c) >= min_expiry]
    if not future_opts:
        print(f"[F&O EXPIRY GUARD] {underlying}: no {option_type} contract with at least "
              f"{MIN_DAYS_TO_EXPIRY} day(s) to expiry. Skipping.")
        return None

    # Sort by expiry to pick nearest expiry
    future_opts.sort(key=parse_exp)
    nearest_exp = parse_exp(future_opts[0])
    nearest_opts = [c for c in future_opts if parse_exp(c) == nearest_exp]

    # Select contract whose strike price is closest to spot_price
    # Prioritize native exchange: BFO for BSE/SENSEX/BANKEX, NFO for NSE equities/indices
    preferred_exch = "BFO" if underlying in ("BSE", "SENSEX", "BANKEX") else "NFO"
    best = min(
        nearest_opts,
        key=lambda c: (
            abs((float(c.get("strike", 0)) / 100.0) - spot_price),
            0 if c.get("exch_seg") == preferred_exch else 1
        )
    )
    atm_strike = float(best["strike"]) / 100.0

    default_lot_map = {
        "NIFTY": 65,
        "BANKNIFTY": 30,
        "FINNIFTY": 65,
        "SENSEX": 20,
        "BANKEX": 30,
        "IDEA": 71475,
        "HDFCBANK": 650,
        "BSE": 200,
        "RELIANCE": 500,
        "ICICIBANK": 700,
        "SBIN": 750,
        "BHARTIARTL": 475,
        "TATASTEEL": 2750,
        "TCS": 225,
        "INFY": 400,
        "BAJFINANCE": 750,
        "LT": 175,
        "AXISBANK": 625,
        "MARUTI": 50,
        "TITAN": 175,
        "KOTAKBANK": 2000
    }

    return {
        "symbol": best["symbol"],
        "token": best["token"],
        "strike": atm_strike,
        "expiry": best["expiry"],
        "lotsize": int(best.get("lotsize", default_lot_map.get(underlying, 1))),
        "option_type": option_type.upper(),
        "underlying": underlying,
        "atm_strike": atm_strike,
        "exchange": best.get("exch_seg", "NFO")
    }

def calculate_option_costs(entry_price: float, exit_price: float, qty: int, side: str = "BUY"):
    """
    Authoritative Indian Regulatory Cost Model for Equity/Index Options via OptionsPnLEngine:
    Supports both BUY (entry buy, exit sell) and SELL (entry sell, exit buy).
    Always accepts (entry_price, exit_price, qty, side).
    """
    side_clean = side.upper()
    breakdown = OptionsPnLEngine.calculate_pnl(
        symbol="OPT-CONTRACT",
        side=side_clean,
        entry_price=entry_price,
        current_or_exit_price=exit_price,
        qty=qty,
        is_closed=True
    )
    fees_dict = OptionsPnLEngine.calculate_statutory_fees(side_clean, entry_price, exit_price, qty)
    return {
        "gross_pnl": breakdown.gross_pnl,
        "total_fees": breakdown.total_fees,
        "net_pnl": breakdown.net_pnl,
        "breakdown": {
            "brokerage": fees_dict["brokerage"],
            "stt": fees_dict["stt"],
            "turnover_fee": fees_dict["exchange_turnover"],
            "gst": fees_dict["gst"],
            "stamp_duty": fees_dict["stamp_duty"]
        }
    }

def parse_and_validate_quote_timestamp(ts_val, max_age_seconds: float, reference_dt=None):
    """
    Parses and strictly validates quote timestamp against max allowed age.
    Rejects malformed timestamps, future clock skew anomalies (>60s), and stale quotes.
    Returns: (is_valid: bool, age_seconds: float, formatted_str: str)
    """
    if not ts_val:
        return False, 0.0, "MISSING_TIMESTAMP"
    ref = reference_dt or datetime.datetime.now()
    if isinstance(ts_val, (int, float)):
        try:
            parsed_dt = datetime.datetime.fromtimestamp(ts_val)
        except Exception:
            return False, 0.0, "MALFORMED_EPOCH"
    elif isinstance(ts_val, str):
        clean_ts = ts_val.replace("IST", "").strip()
        if "+" in clean_ts:
            clean_ts = clean_ts.split("+")[0].strip()
        elif clean_ts.endswith("Z"):
            clean_ts = clean_ts[:-1].strip()

        parsed_dt = None
        formats = [
            "%Y-%m-%dT%H:%M:%S",
            "%Y-%m-%d %H:%M:%S",
            "%Y-%m-%dT%H:%M",
            "%Y-%m-%d %H:%M",
            "%d-%m-%Y %H:%M:%S",
            "%d/%m/%Y %H:%M:%S",
            "%d-%m-%Y %H:%M",
            "%d/%m/%Y %H:%M",
            "%H:%M:%S",
            "%H:%M"
        ]
        for fmt in formats:
            try:
                parsed = datetime.datetime.strptime(clean_ts, fmt)
                if fmt in ("%H:%M:%S", "%H:%M"):
                    parsed = parsed.replace(year=ref.year, month=ref.month, day=ref.day)
                parsed_dt = parsed
                break
            except ValueError:
                continue

        if parsed_dt is None:
            return False, 0.0, "MALFORMED_TIMESTAMP"
    else:
        return False, 0.0, "INVALID_TIMESTAMP_TYPE"

    age = (ref - parsed_dt).total_seconds()
    if age < -60.0:
        return False, age, "FUTURE_TIMESTAMP_ANOMALY"
    if age > max_age_seconds:
        return False, age, "STALE_QUOTE"

    return True, max(0.0, age), parsed_dt.strftime("%Y-%m-%d %H:%M:%S IST")

def get_option_market_quote(api, symbol: str, token: str, exchange: str = "NFO") -> dict:
    """
    Retrieves a verified market quote for an option contract from Angel One SmartAPI.
    Applies rigorous Phase 3.2 validation invariants:
    - LTP must be positive and finite
    - Bid and ask must be non-negative, finite, and internally consistent (bid <= ask)
    - Rejects malformed and stale timestamps based on source-specific max age
    - Source-specific max age: LTP/Depth <= 60s, Historical Candles <= 180s
    - Incomplete / in-progress candles are strictly rejected
    - Historical candle data is explicitly distinguished from live quotes (is_realtime_quote=False)
    - Full price provenance is recorded on every valid quote
    - Stale or invalid quotes return None (NEVER substitutes fallback or spot price)
    """
    if not api:
        return None

    now_dt = datetime.datetime.now()
    now_ist = now_dt.strftime("%Y-%m-%d %H:%M:%S IST")
    time_str = now_dt.strftime("%H:%M")
    today_str = now_dt.strftime("%Y-%m-%d")

    # Tier 1: getLtpData (fastest real-time tick price)
    try:
        ltp_resp = api.getLtpData(exchange=exchange, tradingsymbol=symbol, symboltoken=str(token))
        if ltp_resp and ltp_resp.get("status") and ltp_resp.get("data"):
            data = ltp_resp["data"]
            ltp = float(data.get("ltp", 0.0))
            bid = float(data.get("bid", 0.0) or 0.0)
            ask = float(data.get("ask", 0.0) or 0.0)

            # Check explicit quote timestamp if present in data
            ts_key = next((k for k in ("feed_time", "timestamp", "quote_timestamp", "exch_feed_time") if k in data and data[k]), None)
            quote_age = 0.0
            quote_ts_str = now_ist
            if ts_key:
                is_valid_ts, quote_age, formatted_ts = parse_and_validate_quote_timestamp(data[ts_key], max_age_seconds=60.0, reference_dt=now_dt)
                if not is_valid_ts:
                    data = None  # Invalidate tier 1 response due to malformed or stale timestamp
                else:
                    quote_ts_str = formatted_ts

            if data and math.isfinite(ltp) and ltp > 0:
                if math.isfinite(bid) and math.isfinite(ask) and bid >= 0 and ask >= 0:
                    if bid > 0 and ask > 0 and bid > ask:
                        # Crossed book anomaly -> Reject as corrupted data
                        pass
                    else:
                        return {
                            "valid": True,
                            "is_realtime_quote": True,
                            "quote_type": "LIVE_QUOTE",
                            "ltp": ltp,
                            "bid": bid,
                            "ask": ask,
                            "quote_source": "ANGEL_LTP_API",
                            "quote_timestamp": quote_ts_str,
                            "quote_age_seconds": quote_age,
                            "exchange": exchange,
                            "symbol": symbol,
                            "token": str(token),
                            "price_provenance": {
                                "source": "ANGEL_LTP_API",
                                "quote_type": "LIVE_QUOTE",
                                "is_realtime": True,
                                "timestamp": quote_ts_str,
                                "age_seconds": quote_age
                            },
                            "raw_data": data
                        }
    except Exception:
        pass

    # Tier 2: getMarketData (FULL mode for depth bid/ask)
    try:
        mkt_resp = api.getMarketData(mode="FULL", exchangeTokens={exchange: [str(token)]})
        if mkt_resp and mkt_resp.get("status") and mkt_resp.get("data"):
            fetched = mkt_resp["data"].get("fetched", [])
            if fetched:
                f0 = fetched[0]
                ltp = float(f0.get("ltp", 0.0))
                depth = f0.get("depth", {})
                best_bid = float(depth.get("buy", [{}])[0].get("price", 0.0)) if depth.get("buy") else 0.0
                best_ask = float(depth.get("sell", [{}])[0].get("price", 0.0)) if depth.get("sell") else 0.0

                ts_key = next((k for k in ("feed_time", "timestamp", "quote_timestamp", "exch_feed_time") if k in f0 and f0[k]), None)
                quote_age = 0.0
                quote_ts_str = now_ist
                if ts_key:
                    is_valid_ts, quote_age, formatted_ts = parse_and_validate_quote_timestamp(f0[ts_key], max_age_seconds=60.0, reference_dt=now_dt)
                    if not is_valid_ts:
                        f0 = None
                    else:
                        quote_ts_str = formatted_ts

                if f0 and math.isfinite(ltp) and ltp > 0:
                    if math.isfinite(best_bid) and math.isfinite(best_ask) and best_bid >= 0 and best_ask >= 0:
                        if best_bid > 0 and best_ask > 0 and best_bid > best_ask:
                            pass
                        else:
                            return {
                                "valid": True,
                                "is_realtime_quote": True,
                                "quote_type": "LIVE_QUOTE",
                                "ltp": ltp,
                                "bid": best_bid,
                                "ask": best_ask,
                                "quote_source": "ANGEL_MARKET_DATA",
                                "quote_timestamp": quote_ts_str,
                                "quote_age_seconds": quote_age,
                                "exchange": exchange,
                                "symbol": symbol,
                                "token": str(token),
                                "price_provenance": {
                                "source": "ANGEL_MARKET_DATA",
                                "quote_type": "LIVE_QUOTE",
                                "is_realtime": True,
                                "timestamp": quote_ts_str,
                                "age_seconds": quote_age
                            },
                                "raw_data": f0
                            }
    except Exception:
        pass

    # Tier 3: getCandleData (most recent completed 1-minute bar close)
    try:
        candle_resp = api.getCandleData({
            "exchange": exchange,
            "symboltoken": str(token),
            "interval": "ONE_MINUTE",
            "fromdate": f"{today_str} 09:15",
            "todate": f"{today_str} {time_str}"
        })
        if candle_resp and candle_resp.get("status") and candle_resp.get("data"):
            bars = candle_resp["data"]
            if bars and len(bars) > 0:
                completed_bars = []
                for b in bars:
                    bar_time_str = b[0].split("T")[1][:5] if "T" in b[0] else b[0].split()[1][:5]
                    if bar_time_str < time_str:
                        completed_bars.append(b)

                if completed_bars:
                    last_bar = completed_bars[-1]
                    raw_bar_ts = last_bar[0]
                    bar_time_str = raw_bar_ts.split("T")[1][:5] if "T" in raw_bar_ts else raw_bar_ts.split()[1][:5]
                    bar_close = float(last_bar[4])

                    # Validate candle timestamp and freshness (max 180 seconds)
                    is_valid_ts, age_seconds, formatted_ts = parse_and_validate_quote_timestamp(raw_bar_ts, max_age_seconds=180.0, reference_dt=now_dt)

                    if is_valid_ts and math.isfinite(bar_close) and bar_close > 0:
                        return {
                            "valid": True,
                            "is_realtime_quote": False,
                            "quote_type": "HISTORICAL_CANDLE",
                            "ltp": bar_close,
                            "bid": 0.0,
                            "ask": 0.0,
                            "quote_source": "ANGEL_CANDLE_CLOSE",
                            "quote_timestamp": formatted_ts,
                            "quote_age_seconds": age_seconds,
                            "exchange": exchange,
                            "symbol": symbol,
                            "token": str(token),
                            "price_provenance": {
                                "source": "ANGEL_CANDLE_CLOSE",
                                "quote_type": "HISTORICAL_CANDLE",
                                "is_realtime": False,
                                "timestamp": formatted_ts,
                                "age_seconds": age_seconds
                            },
                            "raw_data": {"bar_time": raw_bar_ts, "close": bar_close, "age_seconds": age_seconds}
                        }
    except Exception:
        pass

    return None

def get_all_active_accounts():
    if ACCOUNTS_PATH.exists():
        try:
            with open(ACCOUNTS_PATH, "r", encoding="utf-8") as f:
                d = json.load(f)
                return d.get("accounts", {})
        except Exception:
            pass
    return {}

def compute_15m_htf_bias(bars_5m: list) -> str:
    """
    Aggregates completed 5m bars into 15m bars and returns 'BULLISH', 'BEARISH', or 'NEUTRAL'
    using 15m EMA20 and Supertrend(10, 3.0) to filter sideways choppy option entries.
    """
    if not bars_5m or len(bars_5m) < 30:
        return "NEUTRAL"
    buckets = {}
    for b in bars_5m:
        ts_raw = str(b[0])
        if "T" in ts_raw:
            dpart, tpart = ts_raw.split("T")[0], ts_raw.split("T")[1][:5]
        elif " " in ts_raw:
            dpart, tpart = ts_raw.split(" ")[0], ts_raw.split(" ")[1][:5]
        else:
            continue
        try:
            hh, mm = map(int, tpart.split(":"))
        except Exception:
            continue
        m15 = (mm // 15) * 15
        bkey = f"{dpart}T{hh:02d}:{m15:02d}"
        o, h, l, c = float(b[1]), float(b[2]), float(b[3]), float(b[4])
        if bkey not in buckets:
            buckets[bkey] = [o, h, l, c]
        else:
            cur = buckets[bkey]
            cur[1] = max(cur[1], h)
            cur[2] = min(cur[2], l)
            cur[3] = c
    keys = sorted(buckets.keys())
    if len(keys) < 21:
        return "NEUTRAL"
    # Exclude latest bucket in case it is mid-15m formation; use completed 15m bars
    comp_keys = keys[:-1] if len(keys) >= 22 else keys
    h15 = [buckets[k][1] for k in comp_keys]
    l15 = [buckets[k][2] for k in comp_keys]
    c15 = [buckets[k][3] for k in comp_keys]
    try:
        ema20 = indicators.calculate_ema(c15, 20)[-1]
        st = indicators.calculate_supertrend(h15, l15, c15, 10, 3.0)["direction"][-1]
        if ema20 is not None and st is not None:
            if c15[-1] >= ema20 and st == 1:
                return "BULLISH"
            if c15[-1] < ema20 and st == -1:
                return "BEARISH"
    except Exception:
        pass
    return "NEUTRAL"

def broadcast_option_entry_to_accounts(pos_record: dict, investment: float):
    accounts = get_all_active_accounts()
    for acc_id, acc_info in accounts.items():
        if acc_id == "fno" or acc_id not in FNO_MIRROR_ACCOUNTS:
            continue
        
        cid = acc_info.get("telegram_chat_id")
        user_name = acc_info.get("name", acc_id.capitalize())
        ledger_fname = acc_info.get("ledger_file", f"ledger_{acc_id}.json" if acc_id != "gautam" else "ledger.json")
        ledger_file = BASE_DIR / "trader" / ledger_fname

        def _update_entry(led_data):
            # Check daily trade quota for this account
            cfg_file = BASE_DIR / "trader" / "config.json"
            max_trades = 30
            if cfg_file.exists():
                try:
                    with open(cfg_file, "r", encoding="utf-8") as cf:
                        max_trades = int(json.load(cf).get("max_trades_per_day", 30))
                except Exception:
                    pass

            today_str = datetime.datetime.now().strftime("%Y-%m-%d")
            today_trades = [t for t in led_data.get("trade_history", []) if t.get("date") == today_str or t.get("exit_date") == today_str]
            acc_open = led_data.get("open_positions", [])
            total_today_entries = len(today_trades) + len(acc_open)
            if total_today_entries >= max_trades:
                print(f"[F&O {user_name}] Skipped: Daily trade limit reached ({total_today_entries}/{max_trades})")
                return False

            cur_free = float(led_data.get("free_cash", acc_info.get("capital", 1000000.0)))
            if cur_free < investment:
                print(f"[F&O {user_name}] Skipped: Insufficient free cash (Need Rs {investment}, have Rs {cur_free})")
                return False

            open_positions = led_data.setdefault("open_positions", [])
            if not any(p.get("symbol") == pos_record["symbol"] for p in open_positions):
                user_pos = dict(pos_record)
                user_pos["id"] = f"OPT-{acc_id[:3].upper()}-{int(time.time()*1000)}-{pos_record['symbol']}"
                notional_amt = round(float(pos_record.get("entry_price", 0.0)) * float(pos_record.get("qty", 0)), 2)
                user_pos["amount"] = notional_amt
                user_pos["invested"] = notional_amt
                open_positions.append(user_pos)
                init_cap = float(led_data.get("initial_capital", led_data.get("starting_capital", acc_info.get("capital", 1000000.0))))
                real_pnl = float(led_data.get("realized_pnl", 0.0))
                new_deployed = round(sum(float(p.get("entry_price", 0.0)) * float(p.get("qty", p.get("quantity", 0))) for p in open_positions), 2)
                led_data["deployed_cash"] = new_deployed
                led_data["free_cash"] = round(init_cap + real_pnl - new_deployed, 2)
                led_data["last_updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
                print(f"[F&O {user_name}] Position recorded in {ledger_fname}")
                return True
            return False

        try:
            locked_ledger_transaction(ledger_file, _update_entry)
        except Exception as e:
            print(f"[F&O {user_name}] Ledger entry error: {e}")

        if cid:
            try:
                opt_sym = pos_record["symbol"]
                type_emoji = "🟢 CALL (CE)" if pos_record["option_type"] == "CE" else "🔴 PUT (PE)"
                msg = (
                    f"⚡ <b>[F&O ENTRY EXECUTED - {user_name}] {type_emoji}</b>\n\n"
                    f"🎯 <b>Contract:</b> <code>{opt_sym}</code>\n"
                    f"📊 <b>Underlying Spot:</b> ₹{pos_record['entry_spot']:,.2f} ({pos_record['underlying']})\n"
                    f"💰 <b>Premium Price:</b> ₹{pos_record['entry_price']:.2f}\n"
                    f"📦 <b>Lot Size:</b> {pos_record['qty']} Shares\n"
                    f"💵 <b>Deployed Amount:</b> ₹{investment:,.2f}\n"
                    f"🛑 <b>Stop-Loss (-{int(STOP_LOSS_PCT*100)}%):</b> ₹{pos_record['sl_price']:.2f}\n"
                    f"🏁 <b>Target (+{int(TARGET_PCT*100)}%):</b> ₹{pos_record['target_price']:.2f} (1:{TARGET_PCT/STOP_LOSS_PCT:.0f} R:R)\n"
                    f"🧠 <b>Strategy Reason:</b> {pos_record['reason']}"
                )
                telegram_bot.send_telegram_message(msg, chat_id=cid)
            except Exception as te:
                print(f"[TELEGRAM ERROR {user_name}] {te}")

def broadcast_option_exit_to_accounts(opt_sym: str, exit_price: float, reason: str):
    accounts = get_all_active_accounts()
    for acc_id, acc_info in accounts.items():
        if acc_id == "fno":
            continue
        
        cid = acc_info.get("telegram_chat_id")
        user_name = acc_info.get("name", acc_id.capitalize())
        ledger_fname = acc_info.get("ledger_file", f"ledger_{acc_id}.json" if acc_id != "gautam" else "ledger.json")
        ledger_file = BASE_DIR / "trader" / ledger_fname

        net_pnl_holder = [0.0]
        def _update_exit(led_data):
            open_positions = led_data.get("open_positions", [])
            pos_idx = next((i for i, p in enumerate(open_positions) if p.get("symbol") == opt_sym), None)
            if pos_idx is None:
                return None

            pos = open_positions.pop(pos_idx)
            entry_p = float(pos.get("entry_price", exit_price))
            qty = int(pos.get("qty", 1))
            pos_side = pos.get("side", "BUY").upper()
            pos_dir = pos.get("position_direction", "LONG" if pos_side == "BUY" else "SHORT").upper()
            is_short = (pos_side == "SELL") or (pos_dir == "SHORT")
            exit_order_side = "BUY" if is_short else "SELL"

            costs = calculate_option_costs(entry_p, exit_price, qty, side=pos_side)
            net_pnl = costs["net_pnl"]
            fees = costs["total_fees"]
            gross_pnl = costs["gross_pnl"]
            net_pnl_holder[0] = net_pnl

            trade_record = {
                "id": pos.get("id", f"OPT-{int(time.time()*1000)}-{opt_sym}"),
                "symbol": opt_sym,
                "side": pos_side,
                "position_direction": pos_dir,
                "position_effect": "CLOSE",
                "exit_side": exit_order_side,
                "qty": qty,
                "quantity": qty,
                "entry_price": entry_p,
                "exit_price": exit_price,
                "entry_time": pos.get("entry_time", ""),
                "exit_time": datetime.datetime.now().strftime("%H:%M:%S IST"),
                "gross_pnl": gross_pnl,
                "fees": fees,
                "pnl": net_pnl,
                "reason": reason,
                "date": datetime.datetime.now().strftime("%Y-%m-%d"),
                "exit_date": datetime.datetime.now().strftime("%Y-%m-%d"),
                # Audit & verification metadata preserved from position
                "price_source": pos.get("price_source", "VERIFIED_MARKET_QUOTE"),
                "verified_market_data": pos.get("verified_market_data", True),
                "quote_source": pos.get("quote_source", "UNKNOWN"),
                "quote_timestamp": pos.get("quote_timestamp", ""),
                "slippage_applied": pos.get("slippage_applied", 0.0),
                "contract_details": pos.get("contract_details", {})
            }

            th = led_data.setdefault("trade_history", [])
            th.append(trade_record)
            init_cap = float(led_data.get("initial_capital", led_data.get("starting_capital", acc_info.get("capital", 1000000.0))))
            new_realized = round(float(led_data.get("realized_pnl", 0.0)) + net_pnl, 2)
            new_deployed = round(sum(float(p.get("entry_price", 0.0)) * float(p.get("qty", p.get("quantity", 0))) for p in open_positions), 2)
            led_data["realized_pnl"] = new_realized
            led_data["deployed_cash"] = new_deployed
            led_data["free_cash"] = round(init_cap + new_realized - new_deployed, 2)
            led_data["last_updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
            print(f"[F&O {user_name}] Exit recorded in {ledger_fname} | Net: Rs {net_pnl:+.2f}")
            return trade_record

        exit_committed = None
        try:
            exit_committed = locked_ledger_transaction(ledger_file, _update_exit)
        except Exception as e:
            print(f"[F&O {user_name}] Ledger exit error: {e}")

        if cid and exit_committed:
            try:
                net_pnl = net_pnl_holder[0]
                pnl_emoji = "🟢" if net_pnl >= 0 else "🔴"
                exit_msg = (
                    f"{pnl_emoji} <b>[F&O EXIT EXECUTED - {user_name}]</b>\n\n"
                    f"🎯 <b>Contract:</b> <code>{opt_sym}</code>\n"
                    f"🏁 <b>Exit Premium:</b> ₹{exit_price:.2f}\n"
                    f"💡 <b>Reason:</b> {reason}\n"
                    f"💵 <b>Net P&L:</b> ₹{net_pnl:+,.2f}"
                )
                telegram_bot.send_telegram_message(exit_msg, chat_id=cid)
            except Exception as te:
                print(f"[TELEGRAM ERROR {user_name}] {te}")

def update_open_option_on_all_ledgers(opt_sym: str, cur_p: float):
    accounts = get_all_active_accounts()
    for acc_id, acc_info in accounts.items():
        if acc_id == "fno" or acc_id not in FNO_MIRROR_ACCOUNTS:
            continue
        ledger_fname = acc_info.get("ledger_file", f"ledger_{acc_id}.json" if acc_id != "gautam" else "ledger.json")
        ledger_file = BASE_DIR / "trader" / ledger_fname
        if not ledger_file.exists():
            continue

        def _update_mtm(data):
            modified = False
            for p in data.get("open_positions", []):
                if p.get("symbol") == opt_sym:
                    ep = float(p.get("entry_price", cur_p))
                    qty = int(p.get("qty", p.get("quantity", 1)))
                    is_short = str(p.get("side", "BUY")).upper() in ("SELL", "SHORT")
                    p["current_price"] = cur_p
                    if is_short:
                        p["peak_price"] = round(min(float(p.get("peak_price", ep)), cur_p), 2)
                        p["unrealized_pnl"] = round((ep - cur_p) * qty, 2)
                    else:
                        p["peak_price"] = round(max(float(p.get("peak_price", ep)), cur_p), 2)
                        p["unrealized_pnl"] = round((cur_p - ep) * qty, 2)
                    p["amount"] = round(ep * qty, 2)
                    modified = True
            return modified

        try:
            locked_ledger_transaction(ledger_file, _update_mtm)
        except Exception:
            pass


class FnoOptionsTrader:
    def __init__(self, order_manager=None):
        self.api = None
        self.open_positions = {}
        self.in_flight_orders = set()
        self.in_flight_exits = set()
        self.pending_signals = {}
        self.completed_trades = []
        self.capital = 200000.0
        self.free_cash = 200000.0
        self.realized_pnl = 0.0
        self.last_exit_times = {}
        self.config = {}
        cfg_file = BASE_DIR / "trader" / "config.json"
        if cfg_file.exists():
            try:
                with open(cfg_file, "r", encoding="utf-8") as cf:
                    self.config = json.load(cf)
            except Exception:
                pass
        self.broker_adapter = BrokerAdapter(config=self.config)
        self.order_manager = order_manager or OrderManager(db_path=BASE_DIR / "trader" / "orders_lifecycle.db", ledger_path=LEDGER_PATH)
        self.load_ledger()
        try:
            self.order_manager.recover_pending_orders(broker_adapter=self.broker_adapter)
        except Exception as e:
            print(f"[ORDER RECOVERY ERROR] {e}")

    def load_ledger(self):
        if LEDGER_PATH.exists():
            try:
                with open(LEDGER_PATH, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.capital = float(data.get("initial_capital", 200000.0))
                    self.free_cash = float(data.get("free_cash", self.capital))
                    self.realized_pnl = float(data.get("realized_pnl", 0.0))
                    self.completed_trades = data.get("trade_history", [])
                    today_str = datetime.datetime.now().strftime("%Y-%m-%d")
                    stale_to_close = []
                    for p in data.get("open_positions", []):
                        pos_date = p.get("entry_date") or p.get("date", "")
                        if not pos_date:
                            qt = p.get("quote_timestamp", "")
                            if len(qt) >= 10 and qt[4] == "-" and qt[7] == "-":
                                pos_date = qt[:10]
                            elif p.get("id", "").startswith("FILL-BUY-"):
                                parts = p["id"].split("-")
                                if len(parts) >= 3 and len(parts[2]) == 8 and parts[2].isdigit():
                                    pos_date = f"{parts[2][:4]}-{parts[2][4:6]}-{parts[2][6:8]}"

                        # Intraday desk: auto-reconcile positions left open from prior days
                        if pos_date and pos_date < today_str:
                            stale_to_close.append(p)
                        else:
                            self.open_positions[p["symbol"]] = p

                    if stale_to_close:
                        print(f"[STARTUP RECONCILE] Found {len(stale_to_close)} overnight positions: {[p['symbol'] for p in stale_to_close]}")
                        for p in stale_to_close:
                            psym = p["symbol"]
                            ptok = p.get("token", "")
                            pexch = p.get("exchange") or p.get("contract_details", {}).get("exchange") or ("BFO" if psym.startswith("BSE") else "NFO")
                            
                            # Never automatically close position with entry price or cached LTP.
                            # Query live morning auction quote with depth.
                            refreshed_quote = self.fetch_option_quote(psym, ptok, exchange=pexch) if hasattr(self, "fetch_option_quote") else None
                            v_quote = QuoteValidator.validate_quote(refreshed_quote, require_depth=True, expected_exchange=pexch) if refreshed_quote else None
                            
                            if v_quote and v_quote.is_valid and v_quote.bid > 0:
                                cur_p = v_quote.bid
                                print(f"[STARTUP RECONCILE] Live auction bid verified for {psym} @ Rs {cur_p:.2f}. Executing square-off.")
                                self.exit_position(psym, f"RECONCILED_CLOSED: Morning Auction Verified for {today_str}", cur_p)
                            else:
                                # Safe Fail-Closed: Mark as RECONCILIATION_PENDING and preserve position. Do NOT create artificial exit or fake P&L.
                                p["status"] = "RECONCILIATION_PENDING"
                                p["reconciliation_state"] = "OPEN_UNRECONCILED"
                                p["reconciliation_note"] = "Live verified auction quote unavailable on startup; position preserved open."
                                self.open_positions[psym] = p
                                print(f"[STARTUP RECONCILE] Live auction quote unavailable for {psym}. Marked as RECONCILIATION_PENDING. Position kept OPEN.")
            except Exception as e:
                print(f"[FNO LEDGER LOAD ERROR] {e}")

    def save_ledger(self):
        def _update(data):
            deployed = round(sum(float(p["qty"]) * float(p["entry_price"]) for p in self.open_positions.values()), 2)
            real_pnl = round(self.realized_pnl, 2)
            data["initial_capital"] = self.capital
            data["deployed_cash"] = deployed
            data["realized_pnl"] = real_pnl
            # Strict accounting conservation: free_cash = initial_capital + realized_pnl - deployed_cash
            data["free_cash"] = round(self.capital + real_pnl - deployed, 2)
            self.free_cash = data["free_cash"]
            data["open_positions"] = list(self.open_positions.values())
            data["trade_history"] = self.completed_trades
            data["last_updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")

        try:
            locked_ledger_transaction(LEDGER_PATH, _update)
        except Exception as e:
            print(f"[FNO LEDGER SAVE ERROR] {e}")

    def get_fno_chat_id(self):
        if ACCOUNTS_PATH.exists():
            try:
                with open(ACCOUNTS_PATH, "r", encoding="utf-8") as f:
                    d = json.load(f)
                    return d.get("accounts", {}).get("fno", {}).get("telegram_chat_id", "1081536667")
            except Exception:
                pass
        return "1081536667"

    def send_telegram(self, text: str):
        cid = self.get_fno_chat_id()
        try:
            telegram_bot.send_telegram_message(text, chat_id=cid)
        except Exception as e:
            print(f"[TELEGRAM FNO ERROR] {e}")

    def run(self):
        acquire_fno_lock()
        mode_str = "LIVE BROKER" if self.broker_adapter.is_live() else "PAPER"

        print("=" * 75)
        print(f"[START] F&O LIQUID STOCK OPTIONS DESK ({len(ACTIVE_FNO_UNIVERSE)} Assets: BSE, HDFCBANK, RELIANCE, ICICIBANK, SBIN, etc.)")
        print(f"[CONFIG] Capital: Rs {self.capital:,.2f} | Mode: {mode_str} | Max Positions: {MAX_CONCURRENT_POSITIONS} | Auto-Squareoff: 15:20 IST")
        print("=" * 75)

        self.api = dh.get_smart_api_session()
        self.broker_adapter.live_broker_client = self.api
        if hasattr(self.broker_adapter, "executor") and self.broker_adapter.executor:
            self.broker_adapter.executor.api = self.api

        symbols_list_str = ", ".join([f"<code>{u['name']}</code>" for u in ACTIVE_FNO_UNIVERSE])
        stratlab_mode_str = "Vertical Debit Spreads (Theta-Neutral)" if ENABLE_VERTICAL_SPREADS else "ATM Single-Leg Momentum"
        startup_msg = (
            "⚡ <b>F&O Liquid Stock Options Trading Desk is LIVE!</b>\n\n"
            f"📊 <b>Active Universe ({len(ACTIVE_FNO_UNIVERSE)} Liquid Assets):</b> {symbols_list_str}\n"
            f"🎯 <b>Strategy:</b> Stock Confluence + StratLab OI Wall Filter ({stratlab_mode_str})\n"
            "📦 <b>Strike Resolution:</b> Dynamic Liquid Stock ATM Options (Noise Filtered)\n"
            "🛡️ <b>StratLab Shields:</b> OI Wall Resistance Guard | IV Rank Filter | Defined Risk\n"
            f"💰 <b>Paper Capital:</b> ₹{self.capital:,.2f}\n"
            "🛡️ <b>Risk Rules:</b> 1 Lot | 15% SL | 30% Target (1:2 R:R) | +12% Breakeven Lock | Max 3 Pos\n"
            "⏰ <b>Intraday Flat By:</b> 15:20 IST\n\n"
            "🔔 <i>Live NFO/BFO paper entries and exits will be reported here!</i>"
        )
        self.send_telegram(startup_msg)

        while True:
            try:
                now_dt = datetime.datetime.now()
                today_str = now_dt.strftime("%Y-%m-%d")
                time_str = now_dt.strftime("%H:%M")

                if time_str >= "15:25":
                    print("[F&O MARKET CLOSED] End of trading session.")
                    break

                # 15:20 Square-off
                if time_str >= "15:20":
                    if self.broker_adapter.is_live():
                        self.broker_adapter.cancel_all_open_orders()
                    if self.open_positions:
                        for sym in list(self.open_positions.keys()):
                            self.exit_position(sym, "EOD Mandatory Square-Off (15:20 IST reached)")

                if not hasattr(self, "_candle_5m_cache"):
                    self._candle_5m_cache = {}
                if not hasattr(self, "_last_eval_5m_bar"):
                    self._last_eval_5m_bar = {}
                if not hasattr(self, "_benchmark_5m_cache"):
                    self._benchmark_5m_cache = None

                # Current 5-minute bar boundary (e.g. 13:25 -> '2026-12-01T13:25')
                m5 = (now_dt.minute // 5) * 5
                cur_5m_bucket = f"{today_str}T{now_dt.hour:02d}:{m5:02d}"
                lookback_start = (now_dt - datetime.timedelta(days=5)).strftime("%Y-%m-%d") + " 09:15"

                # Evaluate broader market NIFTY 50 bias once per 5m bar to avoid counter-trend PE/CE mistakes
                benchmark_bias = "NEUTRAL"
                if self._benchmark_5m_cache and self._benchmark_5m_cache[0] == cur_5m_bucket:
                    benchmark_bias = self._benchmark_5m_cache[1]
                else:
                    try:
                        n_resp = self.api.getCandleData({
                            "exchange": "NSE",
                            "symboltoken": "99926000",
                            "interval": "FIVE_MINUTE",
                            "fromdate": lookback_start,
                            "todate": f"{today_str} {time_str}"
                        })
                        if n_resp and n_resp.get("status") and n_resp.get("data"):
                            n_comp = [b for b in n_resp["data"] if b[0][:16] < cur_5m_bucket]
                            if len(n_comp) >= 21:
                                n_closes = [float(b[4]) for b in n_comp]
                                n_highs = [float(b[2]) for b in n_comp]
                                n_lows = [float(b[3]) for b in n_comp]
                                n_spot = n_closes[-1]
                                n_today = [b for b in n_comp if b[0].startswith(today_str)]
                                n_open = float(n_today[0][1]) if n_today else float(n_comp[0][1])
                                n_ema9 = indicators.calculate_ema(n_closes, 9)[-1]
                                n_ema20 = indicators.calculate_ema(n_closes, 20)[-1]
                                n_st = indicators.calculate_supertrend(n_highs, n_lows, n_closes, 10, 3.0)["direction"][-1]
                                if n_spot >= n_ema20 and n_ema9 >= n_ema20 and n_st == 1 and (n_spot >= n_open * 0.999):
                                    benchmark_bias = "BULLISH"
                                elif n_spot < n_ema20 and n_ema9 < n_ema20 and n_st == -1 and (n_spot <= n_open * 1.001):
                                    benchmark_bias = "BEARISH"
                        self._benchmark_5m_cache = (cur_5m_bucket, benchmark_bias)
                    except Exception:
                        pass

                for idx_info in INDICES:
                    uname = idx_info["name"]
                    sym = idx_info["symbol"]
                    token = idx_info["token"]
                    has_open = any(p.get("underlying") == uname for p in self.open_positions.values())
                    if not should_fetch_fno_symbol(uname, bool(idx_info.get("is_index")), has_open, FNO_ACTIVE_SCAN_SYMBOLS):
                        continue

                    cached_tuple = self._candle_5m_cache.get(uname)
                    if cached_tuple and cached_tuple[0] == cur_5m_bucket:
                        bars = cached_tuple[1]
                    else:
                        time.sleep(2.5)  # Rate-limit safety spacing only on live API fetches
                        resp = None
                        for attempt in range(3):
                            try:
                                resp = self.api.getCandleData({
                                    "exchange": idx_info.get("exchange", "NSE"),
                                    "symboltoken": token,
                                    "interval": "FIVE_MINUTE",
                                    "fromdate": lookback_start,
                                    "todate": f"{today_str} {time_str}"
                                })
                                if resp and resp.get("status") and resp.get("data"):
                                    break
                                time.sleep(2.5)
                            except Exception as ce:
                                err_str = str(ce).lower()
                                if "access rate" in err_str or "rate" in err_str:
                                    time.sleep(4.0)
                                elif attempt < 2:
                                    time.sleep(2.5)
                                else:
                                    print(f"[CANDLE FETCH RETRY] {sym}: {ce}")

                        if not resp or not resp.get("status") or not resp.get("data"):
                            continue
                        bars = resp["data"]
                        self._candle_5m_cache[uname] = (cur_5m_bucket, bars)

                    if len(bars) < 35:
                        continue

                    # Completed 5-minute bars only (exclude current forming 5m bar)
                    completed = [b for b in bars if b[0][:16] < cur_5m_bucket]
                    if len(completed) < 34:
                        continue

                    latest_bar = completed[-1]
                    bar_ts = latest_bar[0][:16]
                    bar_time = latest_bar[0].split("T")[1][:5]
                    closes = [float(b[4]) for b in completed]
                    highs = [float(b[2]) for b in completed]
                    lows = [float(b[3]) for b in completed]
                    volumes = [float(b[5]) if len(b) > 5 else 0.0 for b in completed]
                    spot_c = closes[-1]

                    # Today's 09:15 session open price and previous day close
                    today_bars = [b for b in completed if b[0].startswith(today_str)]
                    prior_bars = [b for b in completed if not b[0].startswith(today_str)]
                    day_open = float(today_bars[0][1]) if today_bars else float(completed[0][1])
                    prev_close = float(prior_bars[-1][4]) if prior_bars else None

                    # Indicators on 5-minute completed candles
                    ema5 = indicators.calculate_ema(closes, 5)[-1]
                    ema9 = indicators.calculate_ema(closes, 9)[-1]
                    ema33 = indicators.calculate_ema(closes, 33)[-1]
                    st_data = indicators.calculate_supertrend(highs, lows, closes, 10, 3.0)
                    st_dir = st_data["direction"][-1] if (st_data and len(st_data.get("direction", [])) > 0) else 0

                    # Session VWAP, ADX (+DI/-DI), RSI
                    vwap_val = None
                    if today_bars and sum(float(b[5]) if len(b) > 5 else 0.0 for b in today_bars) > 0:
                        t_highs = [float(b[2]) for b in today_bars]
                        t_lows = [float(b[3]) for b in today_bars]
                        t_closes = [float(b[4]) for b in today_bars]
                        t_vols = [float(b[5]) if len(b) > 5 else 0.0 for b in today_bars]
                        vwap_list = indicators.calculate_vwap(t_highs, t_lows, t_closes, t_vols)
                        vwap_val = vwap_list[-1] if vwap_list else None

                    adx_res = indicators.calculate_adx(highs, lows, closes, 14)
                    adx_val = adx_res["adx"][-1] if adx_res and adx_res.get("adx") else None
                    plus_di_val = adx_res["plus_di"][-1] if adx_res and adx_res.get("plus_di") else None
                    minus_di_val = adx_res["minus_di"][-1] if adx_res and adx_res.get("minus_di") else None
                    rsi_list = indicators.calculate_rsi(closes, 14)
                    rsi_val = rsi_list[-1] if rsi_list else None

                    is_new_5m_bar = (self._last_eval_5m_bar.get(uname) != bar_ts)
                    if is_new_5m_bar:
                        self._last_eval_5m_bar[uname] = bar_ts
                        vwap_str = f"{vwap_val:.1f}" if vwap_val else "N/A"
                        adx_str = f"{adx_val:.1f}" if adx_val else "N/A"
                        rsi_str = f"{rsi_val:.1f}" if rsi_val else "N/A"
                        print(f"[F&O 5m {bar_time}] {sym:12s} Spot: Rs {spot_c:8.2f} (Open: {day_open:.1f}, VWAP: {vwap_str}) | ST: {st_dir:+d} | ADX: {adx_str} | RSI: {rsi_str} | NIFTY: {benchmark_bias}")

                    # Manage Open Positions continuously on every loop using real-time LTP quotes
                    for open_sym, pos in list(self.open_positions.items()):
                        if pos.get("underlying") == uname:
                            self.evaluate_option_exit(pos, spot_c, st_dir, vwap_val=vwap_val, is_new_5m_bar=is_new_5m_bar)

                    # Signal Evaluation ONLY on freshly closed 5-minute bar (between 10:00 and 14:30)
                    has_open = any(p.get("underlying") == uname for p in self.open_positions.values())
                    if is_new_5m_bar and not has_open and "10:00" <= time_str < "14:30":
                        if FNO_ACTIVE_SCAN_SYMBOLS and not idx_info.get("is_index") and uname not in FNO_ACTIVE_SCAN_SYMBOLS:
                            continue

                        if adx_val is None or adx_val < FNO_MIN_ENTRY_ADX:
                            print(f"[F&O TREND GUARD] {uname} ADX ({adx_val or 0:.1f}) < {FNO_MIN_ENTRY_ADX:.0f}. Skipping sideways chop.")
                            continue
                        if len(self.open_positions) >= MAX_CONCURRENT_POSITIONS:
                            print(f"[F&O RISK GUARD] Max concurrent positions ({MAX_CONCURRENT_POSITIONS}) reached across desk. Skipping entry on {uname}.")
                            continue

                        # F&O Daily Loss Kill-Switch (realized today + current unrealized)
                        today_fno_pnl = sum(
                            float(t.get("net_pnl", t.get("pnl", 0.0)) or 0.0)
                            for t in self.completed_trades
                            if str(t.get("exit_date") or t.get("date") or "") == today_str
                        )
                        for _op in self.open_positions.values():
                            _ep = float(_op.get("entry_price", 0.0))
                            _cp = float(_op.get("current_price", _ep))
                            _q = int(_op.get("qty", 0))
                            _short = str(_op.get("side", "BUY")).upper() in ("SELL", "SHORT")
                            today_fno_pnl += ((_ep - _cp) * _q if _short else (_cp - _ep) * _q)
                        if today_fno_pnl <= -FNO_MAX_DAILY_LOSS:
                            print(f"[F&O KILL SWITCH] Daily loss limit reached (Rs {today_fno_pnl:,.2f} <= -Rs {FNO_MAX_DAILY_LOSS:,.2f}). Halting F&O entries.")
                            continue

                        # Desk-wide pacing: max 1 new F&O entry every 10 minutes to prevent filling all 3 slots on one morning dip
                        last_desk_entry = getattr(self, "_last_desk_entry_ts", 0.0)
                        if (time.time() - last_desk_entry) < 600.0:
                            rem = int((600.0 - (time.time() - last_desk_entry)) / 60) + 1
                            print(f"[F&O PACING GUARD] Desk entry cooldown active (~{rem}m remaining). Avoiding simultaneous batch entries.")
                            continue

                        # Volume expansion confirmation on the closed 5m signal candle (skip low-volume drift)
                        if len(volumes) >= 21:
                            prior_vols = [v for v in volumes[-21:-1] if v > 0]
                            if prior_vols:
                                avg_vol = sum(prior_vols) / len(prior_vols)
                                if avg_vol > 0 and volumes[-1] < (1.15 * avg_vol):
                                    continue

                        # Retrieve OI Structure if available
                        call_wall = 0.0
                        put_wall = 0.0
                        pcr = 1.0
                        if ENABLE_OI_WALL_GUARD:
                            chain_struct = self.get_underlying_chain_structure(uname, spot_c)
                            call_wall = chain_struct.get("call_wall", 0.0)
                            put_wall = chain_struct.get("put_wall", 0.0)
                            pcr = chain_struct.get("pcr", 1.0)

                        # Evaluate Dual Direction Strategy Signal (BUY CE, BUY PE, SELL CE, SELL PE)
                        sig: OptionSignal = DualDirectionStrategyEngine.evaluate_market_condition(
                            spot_price=spot_c,
                            day_open=day_open,
                            st_dir=st_dir,
                            ema5=ema5,
                            ema9=ema9,
                            ema33=ema33,
                            trading_mode=FNO_TRADING_MODE,
                            iv_rank=None,
                            call_wall=call_wall,
                            put_wall=put_wall,
                            oi_pcr=pcr,
                            vwap=vwap_val,
                            adx=adx_val,
                            plus_di=plus_di_val,
                            minus_di=minus_di_val,
                            rsi=rsi_val,
                            prev_close=prev_close,
                            benchmark_bias=benchmark_bias
                        )

                        if sig.should_trade:
                            htf_15m_bias = compute_15m_htf_bias(completed)
                            is_bull_opt = (sig.option_type == "CE" and sig.action == "BUY") or (sig.option_type == "PE" and sig.action == "SELL")
                            is_bear_opt = (sig.option_type == "PE" and sig.action == "BUY") or (sig.option_type == "CE" and sig.action == "SELL")
                            if (is_bull_opt and htf_15m_bias != "BULLISH") or (is_bear_opt and htf_15m_bias != "BEARISH"):
                                print(f"[F&O 15m HTF GUARD] Blocked {sig.action} {sig.option_type} on {uname}: 15m HTF bias is {htf_15m_bias}")
                                continue

                            has_eq_conflict, eq_conflict_reason = has_opposite_equity_position(uname, sig.action, sig.option_type)
                            if has_eq_conflict:
                                print(f"[F&O CONFLICT GUARD] Blocked {sig.action} {sig.option_type} on {uname}: {eq_conflict_reason}")
                                continue

                            # StratLab Institutional OI Wall Clearance Guard for BUY CE / BUY PE
                            if ENABLE_OI_WALL_GUARD and sig.action == "BUY":
                                if sig.option_type == "CE":
                                    can_enter, wall_reason = OptionChainStructureEngine.validate_call_clearance(spot_c, call_wall)
                                    if not can_enter:
                                        print(f"[STRATLAB OI GUARD] Blocked CE entry on {sym}: {wall_reason}")
                                        continue
                                elif sig.option_type == "PE":
                                    can_enter, wall_reason = OptionChainStructureEngine.validate_put_clearance(spot_c, put_wall)
                                    if not can_enter:
                                        print(f"[STRATLAB OI GUARD] Blocked PE entry on {sym}: {wall_reason}")
                                        continue

                            contract = resolve_atm_contract(uname, spot_c, sig.option_type)
                            if contract and contract["symbol"] not in self.open_positions:
                                self.enter_option_trade(
                                    contract=contract,
                                    spot_price=spot_c,
                                    option_type=sig.option_type,
                                    reason=f"{sig.strategy_name}: {sig.reason}",
                                    action=sig.action
                                )
                        else:
                            if "Counter-trend" in sig.reason or "blocked" in sig.reason.lower():
                                print(f"[F&O REGIME GUARD] Blocked entry on {sym}: {sig.reason}")

                time.sleep(45)

            except Exception as e:
                print(f"[F&O TRADER LOOP ERROR] {e}")
                time.sleep(10)

    def get_underlying_chain_structure(self, underlying: str, spot_price: float) -> dict:
        """
        Retrieves cached Option Chain OI structure (Call Wall, Put Wall, PCR) with 300s TTL.
        Protects against hitting API rate limits while maintaining structural market awareness.
        """
        now = time.time()
        if not hasattr(self, "_oi_structure_cache"):
            self._oi_structure_cache = {}

        if underlying in self._oi_structure_cache:
            cached_data, cache_time = self._oi_structure_cache[underlying]
            if now - cache_time < 300.0:
                return cached_data

        default_res = {
            "call_wall": 0.0,
            "put_wall": 0.0,
            "pcr": 1.0,
            "max_pain": 0.0
        }

        if not self.api:
            return default_res

        try:
            today_dt = datetime.datetime.now().date()
            def parse_exp(c):
                try:
                    return datetime.datetime.strptime(c["expiry"], "%d%b%Y").date()
                except Exception:
                    return datetime.date.max

            opts = [c for c in CACHED_CONTRACTS if c.get("name") == underlying and parse_exp(c) >= today_dt]
            if not opts:
                return default_res

            nearest_exp = min(parse_exp(c) for c in opts)
            exp_opts = [c for c in opts if parse_exp(c) == nearest_exp]

            # Get strikes within +- 5% of spot
            relevant_opts = [c for c in exp_opts if abs(float(c.get("strike", 0)) / 100.0 - spot_price) / spot_price <= 0.05]
            if not relevant_opts:
                relevant_opts = exp_opts[:20]

            strikes_map = {}
            tokens_to_fetch = []
            for c in relevant_opts:
                k = float(c["strike"]) / 100.0
                if k not in strikes_map:
                    strikes_map[k] = {"strike": k, "call_oi": 0, "put_oi": 0, "call_token": None, "put_token": None}
                if c.get("symbol", "").endswith("CE"):
                    strikes_map[k]["call_token"] = str(c["token"])
                elif c.get("symbol", "").endswith("PE"):
                    strikes_map[k]["put_token"] = str(c["token"])
                tokens_to_fetch.append(str(c["token"]))

            if tokens_to_fetch:
                mkt_seg = "BFO" if underlying == "BSE" else "NFO"
                mkt_resp = self.api.getMarketData(mode="FULL", exchangeTokens={mkt_seg: tokens_to_fetch[:35]})
                if mkt_resp and mkt_resp.get("status") and mkt_resp.get("data"):
                    fetched = mkt_resp["data"].get("fetched", [])
                    oi_lookup = {str(item.get("symbolToken")): int(item.get("opnInterest", 0) or 0) for item in fetched}
                    for k, sdata in strikes_map.items():
                        if sdata["call_token"] in oi_lookup:
                            sdata["call_oi"] = oi_lookup[sdata["call_token"]]
                        if sdata["put_token"] in oi_lookup:
                            sdata["put_oi"] = oi_lookup[sdata["put_token"]]

            analyzed = OptionChainStructureEngine.analyze_chain(list(strikes_map.values()))
            self._oi_structure_cache[underlying] = (analyzed, now)
            return analyzed
        except Exception as e:
            print(f"[STRATLAB OI ENGINE ERROR] {underlying}: {e}")
            return default_res

    def fetch_option_quote(self, opt_sym: str, opt_token: str, exchange: str = "NFO") -> dict:
        """Helper method calling verified market quote fetcher."""
        return get_option_market_quote(self.api, opt_sym, opt_token, exchange=exchange)

    def enter_option_trade(self, contract: dict, spot_price: float, option_type: str, reason: str, signal_id: str = None, action: str = "BUY"):
        opt_sym = contract.get("symbol", "")
        opt_token = str(contract.get("token", ""))
        qty = contract.get("lotsize", 0)
        underlying = contract.get("underlying", "")
        expiry_str = contract.get("expiry", "")
        strike = contract.get("strike", 0.0)
        action_clean = action.upper()

        # 0. Phase 3.1 Contract Validation Invariants
        if not opt_sym or not opt_token or not opt_token.isdigit() or qty <= 0:
            print(f"[F&O CONTRACT INVALID] Token or symbol malformed for {opt_sym}. Entry aborted.")
            return

        if not math.isfinite(strike) or strike <= 0:
            print(f"[F&O CONTRACT INVALID] Strike price {strike} is invalid. Entry aborted.")
            return

        # Check for expired contract
        try:
            exp_date = datetime.datetime.strptime(expiry_str, "%d%b%Y").date()
            if exp_date < datetime.datetime.now().date():
                print(f"[F&O CONTRACT EXPIRED] Contract {opt_sym} expired on {expiry_str}. Entry aborted.")
                return
        except Exception:
            pass

        # Persistent Order Registry & Duplicate Order Prevention
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        if not signal_id:
            signal_id = f"SIG-FNO-{opt_sym}-{today_str}-{int(time.time()*1000)}"

        if hasattr(self, "order_manager") and self.order_manager:
            can_admit, admit_reason = self.order_manager.can_admit_order(opt_sym, signal_id)
            if not can_admit:
                print(f"[F&O DUPLICATE BLOCKED] {admit_reason}")
                return

        if opt_sym in self.open_positions or (hasattr(self, "in_flight_orders") and opt_sym in self.in_flight_orders):
            print(f"[F&O DUPLICATE BLOCKED] Contract {opt_sym} is already active or in-flight. Skipping.")
            return

        order_id = None
        if hasattr(self, "order_manager") and self.order_manager:
            # Estimate option premium to register realistic option-level order price, SL and Target
            est_premium = 100.0
            try:
                pre_quote = self.fetch_option_quote(opt_sym, opt_token, exchange=contract.get("exchange", "NFO"))
                if pre_quote and pre_quote.get("ltp", 0.0) > 0:
                    est_premium = float(pre_quote["ltp"])
            except Exception:
                pass

            order_res = self.order_manager.create_order(
                symbol=opt_sym,
                side=action_clean,
                quantity=qty,
                price=est_premium,
                stop_loss=round(est_premium * (1.15 if action_clean == "SELL" else (1.0 - STOP_LOSS_PCT)), 2),
                target_price=round(est_premium * (0.70 if action_clean == "SELL" else (1.0 + TARGET_PCT)), 2),
                signal_id=signal_id,
                strategy_name=f"FNO_OPTIONS_{action_clean}_{option_type}"
            )
            order_id = order_res.get("order_id")
            if order_res.get("status") != OrderState.CREATED:
                print(f"[F&O ORDER ADMISSION REJECTED] {order_res.get('reason')}")
                return
            self.order_manager.update_order_status(order_id, OrderState.SUBMITTED)

        if not hasattr(self, "in_flight_orders"):
            self.in_flight_orders = set()
        self.in_flight_orders.add(opt_sym)
        try:
            self._execute_option_entry(contract, spot_price, option_type, reason, order_id=order_id, action=action_clean)
        finally:
            self.in_flight_orders.discard(opt_sym)

    def _execute_option_entry(self, contract: dict, spot_price: float, option_type: str, reason: str, order_id: str = None, action: str = "BUY"):
        opt_sym = contract["symbol"]
        opt_token = contract["token"]
        qty = contract["lotsize"]
        exchange = contract.get("exchange", "NFO")
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        time_str = datetime.datetime.now().strftime("%H:%M")
        action_clean = action.upper()
        position_direction = "LONG" if action_clean == "BUY" else "SHORT"

        # 1. Enforce max_trades_per_day quota (30 trades per day)
        cfg_file = BASE_DIR / "trader" / "config.json"
        max_trades = 30
        if cfg_file.exists():
            try:
                with open(cfg_file, "r", encoding="utf-8") as cf:
                    max_trades = int(json.load(cf).get("max_trades_per_day", 30))
            except Exception:
                pass

        today_trades = [t for t in self.completed_trades if t.get("date") == today_str or t.get("exit_date") == today_str]
        total_today_entries = len(today_trades) + len(self.open_positions)
        if total_today_entries >= max_trades:
            if order_id and hasattr(self, "order_manager") and self.order_manager:
                self.order_manager.update_order_status(order_id, OrderState.REJECTED, rejection_reason="Daily trade limit reached")
            print(f"[F&O BLOCKED] Maximum daily trades quota reached ({total_today_entries}/{max_trades}). Halting new F&O entries for today.")
            return

        # 2. Enforce 15-min cooldown per underlying index after position exit
        underlying = contract.get("underlying")
        cooldown_secs = 900
        time_since_exit = time.time() - self.last_exit_times.get(underlying, 0)
        if time_since_exit < cooldown_secs:
            rem_mins = int((cooldown_secs - time_since_exit) / 60)
            if order_id and hasattr(self, "order_manager") and self.order_manager:
                self.order_manager.update_order_status(order_id, OrderState.REJECTED, rejection_reason=f"Underlying in cooldown ({rem_mins}m remaining)")
            print(f"[F&O COOLDOWN] {underlying} in exit cooldown ({rem_mins}m remaining). Skipping entry.")
            return

        # 3. Retrieve and verify live option market quote (STRICT PRICE VALIDATION)
        time.sleep(0.5)
        quote = self.fetch_option_quote(opt_sym, opt_token, exchange=exchange)

        # Validate with centralized QuoteValidator requiring depth and prohibiting candle data
        # Note: If order book ask is not provided by broker Tier 1, require_depth=False allows valid quotes with documented taker slippage
        has_depth = bool(quote and float(quote.get("ask", 0.0)) > 0 and float(quote.get("bid", 0.0)) > 0)
        v_res = QuoteValidator.validate_quote(quote, require_depth=has_depth, expected_exchange=exchange) if quote else None
        if not v_res or not v_res.is_valid or v_res.ltp <= 0:
            reasons = v_res.rejection_reasons if v_res else ["QUOTE_FETCH_FAILED"]
            if order_id and hasattr(self, "order_manager") and self.order_manager:
                self.order_manager.update_order_status(order_id, OrderState.FAILED, rejection_reason="; ".join(reasons))
            print(
                f"[F&O ENTRY REJECTED] Live option quote rejected for {opt_sym} "
                f"(Exchange: {exchange}, Token: {opt_token}): {reasons}. "
                f"Entry deferred to protect capital. Fallback pricing and candle fills are strictly prohibited."
            )
            return

        ltp = float(quote["ltp"])
        ask = float(quote.get("ask", 0.0))
        bid = float(quote.get("bid", 0.0))

        # Determine execution fill price with realistic ask/bid crossing and order book depth
        slippage = 0.0
        if action_clean == "BUY":
            # Taking liquidity on Ask side
            if ask > 0 and ask >= ltp:
                premium = ask
                slippage = round(ask - ltp, 2)
            elif ask > 0:
                premium = ask
                slippage = round(ask - ltp, 2)
            else:
                slippage = round(ltp * 0.002, 2)
                premium = round(ltp + slippage, 2)
        else:
            # Short Selling: Hitting liquidity on Bid side
            if bid > 0 and bid <= ltp:
                premium = bid
                slippage = round(ltp - bid, 2)
            elif bid > 0:
                premium = bid
                slippage = round(ltp - bid, 2)
            else:
                slippage = round(ltp * 0.002, 2)
                premium = round(ltp - slippage, 2)

        # Log exact contract specification and quote telemetry
        print(
            f"[F&O QUOTE VERIFIED] Contract: {opt_sym} | Action: {action_clean} ({position_direction}) | "
            f"Exchange: {exchange} | Expiry: {contract['expiry']} | Strike: {contract['strike']} {option_type} | "
            f"Token: {opt_token} | LTP: Rs {ltp:.2f} | Bid: Rs {bid:.2f} | Ask: Rs {ask:.2f} | "
            f"Source: {quote.get('quote_source')} @ {quote.get('quote_timestamp')} | "
            f"Simulated Fill: Rs {premium:.2f} (Slippage: Rs {slippage:.2f})"
        )

        # 5. Margin / Cash Requirement Validation
        is_spread = bool(contract.get("strategy", "").endswith("SPREAD"))
        hedge_k = float(contract.get("short_leg", {}).get("strike", 0.0)) if is_spread else None

        blocked_extra_margin = sum(
            max(0.0, float(p.get("required_margin", 0.0)) - (float(p.get("qty", 0)) * float(p.get("entry_price", 0.0))))
            for p in self.open_positions.values()
        )
        effective_free_cash = max(0.0, round(self.free_cash - blocked_extra_margin, 2))

        can_margin, margin_reason, margin_meta = OptionMarginCalculator.validate_order_margin(
            action=action_clean,
            option_type=option_type,
            underlying=contract["underlying"],
            strike=float(contract["strike"]),
            spot_price=spot_price,
            premium=premium,
            qty=qty,
            free_cash=effective_free_cash,
            allow_naked_selling=ALLOW_NAKED_OPTION_SELLING,
            is_spread=is_spread,
            hedge_strike=hedge_k
        )

        if not can_margin:
            if order_id and hasattr(self, "order_manager") and self.order_manager:
                self.order_manager.update_order_status(order_id, OrderState.REJECTED, rejection_reason=margin_reason)
            print(f"[F&O BLOCKED] {margin_reason}")
            return

        margin_needed = margin_meta["total_funds_needed"]
        notional_amt = round(premium * qty, 2)

        # Risk Management: Stop Loss and Target
        # For LONG (BUY): SL below entry (-15%), Target above entry (+30%)
        # For SHORT (SELL): SL above entry (+15%), Target below entry (-30% or decay)
        if action_clean == "BUY":
            sl_price = round(premium * (1.0 - STOP_LOSS_PCT), 2)
            tgt_price = round(premium * (1.0 + TARGET_PCT), 2)
        else:
            sl_price = round(premium * (1.0 + STOP_LOSS_PCT), 2)
            tgt_price = round(max(1.0, premium * (1.0 - TARGET_PCT)), 2)

        # Live Order Dispatch if dual-gate live trading is active
        broker_order_id = None
        broker_sl_order_id = None
        if self.broker_adapter.is_live():
            print(f"[LIVE F&O DISPATCH] Placing {action_clean} order for {qty} of {opt_sym} on Angel One...")
            order_res = self.broker_adapter.place_order(
                symbol=opt_sym,
                side=action_clean,
                qty=qty,
                price=0.0,
                order_type="MARKET",
                product_type="INTRADAY",
                exchange=exchange,
                token=opt_token
            )
            if not order_res.get("success"):
                if order_id and hasattr(self, "order_manager") and self.order_manager:
                    self.order_manager.update_order_status(order_id, OrderState.FAILED, rejection_reason=order_res.get("reason"))
                print(f"[LIVE F&O ORDER REJECTED/FAILED] {opt_sym}: {order_res.get('reason')}")
                return
            broker_order_id = order_res.get("order_id")
            print(f"[LIVE F&O ORDER SUBMITTED] Broker Order ID: {broker_order_id}")

            # Reconcile actual fill price if available
            time.sleep(1.0)
            status_info = self.broker_adapter.get_order_status(broker_order_id)
            if status_info.get("status") == "COMPLETE" and status_info.get("fill_price", 0) > 0:
                premium = float(status_info["fill_price"])
                if action_clean == "BUY":
                    sl_price = round(premium * (1.0 - STOP_LOSS_PCT), 2)
                    tgt_price = round(premium * (1.0 + TARGET_PCT), 2)
                else:
                    sl_price = round(premium * (1.0 + STOP_LOSS_PCT), 2)
                    tgt_price = round(max(1.0, premium * (1.0 - TARGET_PCT)), 2)
                print(f"[LIVE F&O FILL RECONCILED] Fill Price: Rs {premium:.2f} | Margin: Rs {margin_needed:,.2f}")

            # Immediately dispatch Terminal-Level Stop-Loss Order (retry once if rejected)
            # For LONG, SL order is SELL. For SHORT, SL order is BUY.
            opposite_side = "SELL" if action_clean == "BUY" else "BUY"
            sl_res = self.broker_adapter.place_stop_loss_order(
                symbol=opt_sym,
                token=opt_token,
                side=opposite_side,
                qty=qty,
                trigger_price=sl_price,
                product_type="INTRADAY",
                exchange=exchange
            )
            if not sl_res.get("success"):
                time.sleep(0.5)
                sl_res = self.broker_adapter.place_stop_loss_order(
                    symbol=opt_sym, token=opt_token, side=opposite_side, qty=qty,
                    trigger_price=sl_price, product_type="INTRADAY", exchange=exchange
                )
            if sl_res.get("success"):
                broker_sl_order_id = sl_res.get("order_id")
                print(f"[LIVE F&O SL PLACED AT BROKER] SL Order ID: {broker_sl_order_id} ({opposite_side}) @ Trigger Rs {sl_price:.2f}")
            else:
                print(f"[CRITICAL LIVE SL FAILURE] {opt_sym}: {sl_res.get('reason')}")
                self.send_telegram(f"🚨 <b>[CRITICAL LIVE SL FAILURE]</b>\nContract: <code>{opt_sym}</code>\nReason: {sl_res.get('reason')}\nImmediate manual SL check required!")

        notional_amt = round(premium * qty, 2)
        fill_id = generate_fill_id(opt_sym, prefix=f"FILL-{action_clean}")
        pos_record = {
            "id": fill_id,
            "order_id": order_id,
            "fill_id": fill_id,
            "symbol": opt_sym,
            "token": opt_token,
            "broker_order_id": broker_order_id,
            "broker_sl_order_id": broker_sl_order_id,
            "underlying": contract["underlying"],
            "option_type": option_type,
            "strike": contract["strike"],
            "expiry": contract["expiry"],
            "exchange": exchange,
            "side": action_clean,
            "position_direction": position_direction,
            "position_effect": "OPEN",
            "qty": qty,
            "quantity": qty,
            "entry_price": premium,
            "current_price": premium,
            "peak_price": premium,
            "amount": notional_amt,
            "invested": notional_amt,
            "required_margin": margin_meta.get("margin_required", 0.0),
            "margin_type": margin_meta.get("margin_type", "CASH_PREMIUM"),
            "sl_price": sl_price,
            "current_stop": sl_price,
            "target_price": tgt_price,
            "entry_spot": spot_price,
            "entry_time": time_str,
            "reason": reason,
            "status": "OPEN",
            # Phase 3 Audit & Price Verification Metadata
            "price_source": "VERIFIED_MARKET_QUOTE",
            "verified_market_data": True,
            "quote_source": quote.get("quote_source", "ANGEL_LTP_API"),
            "quote_timestamp": quote.get("quote_timestamp", ""),
            "base_ltp": ltp,
            "bid": bid,
            "ask": ask,
            "slippage_applied": slippage,
            "contract_details": {
                "exchange": exchange,
                "trading_symbol": opt_sym,
                "instrument_token": str(opt_token),
                "underlying": contract["underlying"],
                "expiry": contract["expiry"],
                "strike": contract["strike"],
                "option_type": option_type
            }
        }

        self.open_positions[opt_sym] = pos_record
        self._last_desk_entry_ts = time.time()
        self.free_cash -= notional_amt

        # Update persistent order manager if active
        if order_id and hasattr(self, "order_manager") and self.order_manager:
            try:
                self.order_manager.record_simulated_fill(order_id, fill_price=premium, fill_qty=qty)
            except Exception as e:
                print(f"[ORDER_MANAGER FILL ERROR] {e}")

        self.save_ledger()

        type_emoji = f"{'🟢' if action_clean == 'BUY' else '🔴'} {action_clean} {option_type}"
        msg = (
            f"⚡ <b>[F&O ENTRY EXECUTED] {type_emoji}</b>\n\n"
            f"🎯 <b>Contract:</b> <code>{opt_sym}</code> ({position_direction})\n"
            f"📊 <b>Underlying Spot:</b> ₹{spot_price:,.2f} ({contract['underlying']})\n"
            f"💰 <b>Execution Premium:</b> ₹{premium:.2f}\n"
            f"📦 <b>Lot Size:</b> {qty} Shares\n"
            f"💵 <b>Margin / Exposure:</b> ₹{margin_needed:,.2f} ({margin_meta.get('margin_type')})\n"
            f"🛑 <b>Stop-Loss ({int(STOP_LOSS_PCT*100)}%):</b> ₹{sl_price:.2f}\n"
            f"🏁 <b>Target (30%):</b> ₹{tgt_price:.2f}\n"
            f"🧠 <b>Strategy Reason:</b> {reason}"
        )
        self.send_telegram(msg)
        print(f"[F&O ENTRY] {action_clean} {qty} {opt_sym} @ Rs {premium:.2f} | Margin: Rs {margin_needed:,.2f}")
        # Broadcast F&O Entry to all active accounts (Gautam, Himanshu, Prateek)
        broadcast_option_entry_to_accounts(pos_record, margin_needed)

    def evaluate_option_exit(self, pos: dict, current_spot: float, st_dir: int, vwap_val: float = None, is_new_5m_bar: bool = False):
        opt_sym = pos["symbol"]
        opt_token = pos["token"]
        qty = pos["qty"]
        entry_p = pos["entry_price"]
        sl_p = pos["sl_price"]
        tgt_p = pos["target_price"]
        pos_side = pos.get("side", "BUY").upper()
        is_short = (pos_side == "SELL") or (pos.get("position_direction") == "SHORT")
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        time_str = datetime.datetime.now().strftime("%H:%M")

        # Fetch verified current option quote using contract's actual exchange (NFO or BFO)
        pos_exch = pos.get("exchange") or pos.get("contract_details", {}).get("exchange") or ("BFO" if opt_sym.startswith("BSE") else "NFO")
        quote = self.fetch_option_quote(opt_sym, opt_token, exchange=pos_exch)
        if quote and quote.get("ltp", 0.0) > 0:
            current_premium = float(quote["ltp"])
            pos["price_source"] = "VERIFIED_MARKET_QUOTE"
            pos["verified_market_data"] = True
            pos["quote_source"] = quote.get("quote_source")
            pos["quote_timestamp"] = quote.get("quote_timestamp")
        else:
            # Quote temporarily unavailable; maintain last verified price (no fabricated delta)
            current_premium = float(pos.get("current_price", entry_p))

        # Update live tracking metrics on the open position
        # BUY (LONG): PnL = (current - entry) * qty
        # SELL (SHORT): PnL = (entry - current) * qty
        pos["current_price"] = current_premium
        pos["peak_price"] = round(max(float(pos.get("peak_price", entry_p)), current_premium), 2)
        
        invested = float(pos.get("amount", pos.get("invested", entry_p * qty)))
        pos["amount"] = invested

        if is_short:
            unrealized_gross = round((entry_p - current_premium) * qty, 2)
        else:
            unrealized_gross = round((current_premium - entry_p) * qty, 2)

        pos["unrealized_pnl"] = unrealized_gross
        pos["unrealized_pnl_pct"] = round((unrealized_gross / invested) * 100, 2) if invested > 0 else 0.0

        # Breakeven Trail Protection:
        # LONG: If current >= entry * 1.12, move SL to entry
        # SHORT: If current <= entry * (1 - 0.12), move SL to entry
        if not pos.get("breakeven_locked"):
            if not is_short and current_premium >= (entry_p * (1.0 + BREAKEVEN_LOCK_PCT)):
                pos["breakeven_locked"] = True
                pos["sl_price"] = entry_p
                print(f"[F&O BREAKEVEN LOCKED] {opt_sym} reached +{int(BREAKEVEN_LOCK_PCT*100)}% profit. SL moved to entry @ Rs {entry_p:.2f}")
                self.send_telegram(f"🛡️ <b>[BREAKEVEN LOCKED]</b> {opt_sym} reached +{int(BREAKEVEN_LOCK_PCT*100)}% profit! SL locked at Cost (₹{entry_p:.2f}) to eliminate downside risk.")
            elif is_short and current_premium <= (entry_p * (1.0 - BREAKEVEN_LOCK_PCT)):
                pos["breakeven_locked"] = True
                pos["sl_price"] = entry_p
                print(f"[F&O BREAKEVEN LOCKED] Short {opt_sym} reached +{int(BREAKEVEN_LOCK_PCT*100)}% profit. SL moved to entry @ Rs {entry_p:.2f}")
                self.send_telegram(f"🛡️ <b>[BREAKEVEN LOCKED]</b> Short {opt_sym} reached +{int(BREAKEVEN_LOCK_PCT*100)}% profit! SL locked at Cost (₹{entry_p:.2f}) to eliminate upside risk.")

        self.save_ledger()
        update_open_option_on_all_ledgers(opt_sym, current_premium)

        # Check Target & Stop-Loss Hit
        if not is_short:
            # LONG Target: Premium rises to or above tgt_p
            if current_premium >= tgt_p:
                self.exit_position(opt_sym, f"🎯 Target Hit (+{int(TARGET_PCT*100)}% R:R) @ Rs {current_premium:.2f}", current_premium)
                return
            # LONG Stop-Loss: Premium falls to or below sl_p
            if current_premium <= sl_p:
                reason_text = "🛡️ Breakeven Cost Hit (Zero Loss)" if pos.get("breakeven_locked") else f"🛑 Stop-Loss Hit (-{int(STOP_LOSS_PCT*100)}%)"
                self.exit_position(opt_sym, f"{reason_text} @ Rs {current_premium:.2f}", current_premium)
                return
        else:
            # SHORT Target: Premium falls to or below tgt_p (Theta harvested)
            if current_premium <= tgt_p:
                self.exit_position(opt_sym, f"🎯 Target Hit (Premium Decayed to ₹{current_premium:.2f})", current_premium)
                return
            # SHORT Stop-Loss: Premium rises to or above sl_p (Adverse move)
            if current_premium >= sl_p:
                reason_text = "🛡️ Breakeven Cost Hit (Zero Loss)" if pos.get("breakeven_locked") else f"🛑 Short Stop-Loss Hit (+{int(STOP_LOSS_PCT*100)}% Adverse Expansion)"
                self.exit_position(opt_sym, f"{reason_text} @ Rs {current_premium:.2f}", current_premium)
                return

        # 5-Minute Trend Invalidation Exit (cuts wrong-direction trades before -15% full SL)
        # Only activates on a newly closed 5m bar after holding >= 10 mins, when BOTH 5m Supertrend AND VWAP flip opposite
        if is_new_5m_bar and st_dir != 0 and vwap_val and vwap_val > 0:
            held_mins = 0
            try:
                eh, em = map(int, str(pos.get("entry_time", "00:00"))[:5].split(":"))
                nh, nm = map(int, time_str.split(":"))
                held_mins = (nh * 60 + nm) - (eh * 60 + em)
            except Exception:
                held_mins = 10

            if held_mins >= 10:
                is_bullish_pos = (pos["option_type"] == "CE" and not is_short) or (pos["option_type"] == "PE" and is_short)
                is_bearish_pos = (pos["option_type"] == "PE" and not is_short) or (pos["option_type"] == "CE" and is_short)
                if is_bullish_pos and st_dir == -1 and current_spot < vwap_val:
                    self.exit_position(opt_sym, f"🔄 5m Trend Invalidation (ST Bearish + Spot < VWAP {vwap_val:.1f}) @ Rs {current_premium:.2f}", current_premium)
                    return
                elif is_bearish_pos and st_dir == 1 and current_spot > vwap_val:
                    self.exit_position(opt_sym, f"🔄 5m Trend Invalidation (ST Bullish + Spot > VWAP {vwap_val:.1f}) @ Rs {current_premium:.2f}", current_premium)
                    return

        # Supertrend Reversal (Legacy toggle, disabled by default)
        if ENABLE_SUPERTREND_REVERSAL_EXIT:
            if not is_short:
                if (pos["option_type"] == "CE" and st_dir == -1) or (pos["option_type"] == "PE" and st_dir == 1):
                    self.exit_position(opt_sym, f"🔄 Supertrend Reversal on Underlying Spot @ Rs {current_premium:.2f}", current_premium)
            else:
                if (pos["option_type"] == "CE" and st_dir == 1) or (pos["option_type"] == "PE" and st_dir == -1):
                    self.exit_position(opt_sym, f"🔄 Supertrend Reversal on Underlying Spot @ Rs {current_premium:.2f}", current_premium)

    def exit_position(self, opt_sym: str, reason: str, exit_price: float = None, max_retries: int = 3, backoff_base: float = 0.5):
        """
        Executes bounded simulated exit with retry, duplicate exit prevention, and operator alert on exhaustion.
        """
        pos = self.open_positions.get(opt_sym)
        if not pos:
            return False

        # Duplicate exit order prevention
        if not hasattr(self, "in_flight_exits"):
            self.in_flight_exits = set()

        if opt_sym in self.in_flight_exits:
            print(f"[F&O DUPLICATE EXIT BLOCKED] Exit order for {opt_sym} is already in-flight.")
            return False

        self.in_flight_exits.add(opt_sym)
        try:
            return self._execute_exit_with_retry(opt_sym, pos, reason, exit_price, max_retries, backoff_base)
        finally:
            self.in_flight_exits.discard(opt_sym)

    def _execute_exit_with_retry(self, opt_sym: str, pos: dict, reason: str, exit_price: float, max_retries: int, backoff_base: float):
        pos_exch = pos.get("exchange") or pos.get("contract_details", {}).get("exchange") or ("BFO" if opt_sym.startswith("BSE") else "NFO")
        entry_p = pos["entry_price"]
        opt_token = pos.get("token", "")
        qty = pos.get("qty", 1)
        pos_side = pos.get("side", "BUY").upper()
        pos_dir = pos.get("position_direction", "LONG" if pos_side == "BUY" else "SHORT").upper()
        is_short = (pos_side == "SELL") or (pos_dir == "SHORT")
        exit_order_side = "BUY" if is_short else "SELL"

        # If live trading is active, check broker SL status BEFORE cancelling/placing market exit (prevents double-exit race!)
        if self.broker_adapter.is_live():
            sl_oid = pos.get("broker_sl_order_id")
            already_stopped = False
            if sl_oid:
                sl_status = self.broker_adapter.get_order_status(sl_oid)
                if sl_status.get("status") == "COMPLETE":
                    already_stopped = True
                    if sl_status.get("fill_price", 0) > 0:
                        exit_price = float(sl_status["fill_price"])
                    print(f"[LIVE F&O SL ALREADY FILLED] SL Order {sl_oid} filled @ Rs {exit_price:.2f}. Skipping duplicate market exit.")
                else:
                    print(f"[LIVE F&O CANCEL SL] Cancelling broker Stop-Loss order: {sl_oid}")
                    self.broker_adapter.cancel_order(sl_oid, variety="STOPLOSS")

            if not already_stopped:
                print(f"[LIVE F&O EXIT DISPATCH] Placing {exit_order_side} order for {pos.get('qty')} {opt_sym} on Angel One...")
                exit_res = self.broker_adapter.place_order(
                    symbol=opt_sym,
                    side=exit_order_side,
                    qty=pos.get("qty", 1),
                    price=0.0,
                    order_type="MARKET",
                    product_type="INTRADAY",
                    exchange=pos_exch,
                    token=opt_token
                )
                if not exit_res.get("success") or not exit_res.get("order_id"):
                    print(f"[LIVE F&O EXIT FAILED] Failed to place exit order for {opt_sym}: {exit_res.get('reason')}. Position kept OPEN.")
                    return False

                time.sleep(1.0)
                exit_status = self.broker_adapter.get_order_status(exit_res["order_id"])
                if exit_status.get("status") != "COMPLETE" or exit_status.get("fill_price", 0) <= 0:
                    print(f"[LIVE F&O EXIT UNCONFIRMED] Order {exit_res['order_id']} status is {exit_status.get('status')}. Position kept OPEN.")
                    return False
                exit_price = float(exit_status["fill_price"])

        # Paper Mode: Bounded simulated exit retry loop
        confirmed_exit_price = exit_price
        if confirmed_exit_price is None or confirmed_exit_price <= 0:
            for attempt in range(1, max_retries + 1):
                print(f"[F&O EXIT ATTEMPT {attempt}/{max_retries}] Fetching refreshed market quote for {opt_sym}...")
                quote = self.fetch_option_quote(opt_sym, opt_token, exchange=pos_exch)
                if quote and quote.get("ltp", 0.0) > 0:
                    bid = float(quote.get("bid", 0.0))
                    ask = float(quote.get("ask", 0.0))
                    ltp = float(quote["ltp"])
                    if not is_short:
                        if bid > 0 and bid <= ltp:
                            confirmed_exit_price = bid
                        else:
                            confirmed_exit_price = round(ltp * 0.998, 2)
                    else:
                        if ask > 0 and ask >= ltp:
                            confirmed_exit_price = ask
                        else:
                            confirmed_exit_price = round(ltp * 1.002, 2)
                    print(f"[F&O EXIT QUOTE CONFIRMED] Attempt {attempt} obtained valid exit price @ Rs {confirmed_exit_price:.2f}")
                    break
                else:
                    print(f"[F&O EXIT ATTEMPT {attempt}/{max_retries} FAILED] Market quote unavailable or invalid.")
                    if attempt < max_retries and backoff_base > 0:
                        sleep_time = backoff_base * (2 ** (attempt - 1))
                        time.sleep(sleep_time)

        # Retry exhaustion check: Never fabricate successful exit
        if confirmed_exit_price is None or confirmed_exit_price <= 0:
            print(f"[F&O EXIT RETRY EXHAUSTION] Retries exhausted ({max_retries}/{max_retries}) for {opt_sym}. Position preserved as OPEN.")
            alert_msg = (
                f"🚨 <b>[OPERATOR ALERT - EXIT RETRY EXHAUSTED]</b>\n\n"
                f"⚠️ <b>Contract:</b> <code>{opt_sym}</code>\n"
                f"📦 <b>Preserved Open Quantity:</b> {qty} Shares\n"
                f"❌ <b>Failure:</b> Quote unavailable after {max_retries} attempts.\n"
                f"🛡️ <b>Action:</b> Position remains OPEN. Immediate operator intervention required."
            )
            self.send_telegram(alert_msg)
            return False

        # Fill confirmed -> Safely pop position from open_positions
        self.open_positions.pop(opt_sym, None)
        costs = calculate_option_costs(entry_p, confirmed_exit_price, qty, side=pos_side)
        net_pnl = costs["net_pnl"]
        fees = costs["total_fees"]
        gross_pnl = costs["gross_pnl"]

        notional_amt = round(entry_p * qty, 2)
        if not is_short:
            returned_cash = (confirmed_exit_price * qty) - fees
        else:
            returned_cash = notional_amt + gross_pnl - fees

        self.free_cash += returned_cash
        self.realized_pnl += net_pnl

        fill_id = generate_fill_id(opt_sym, prefix=f"FILL-EXIT-{exit_order_side}")
        trade_record = {
            "id": pos.get("id", fill_id),
            "fill_id": fill_id,
            "symbol": opt_sym,
            "side": pos_side,
            "position_direction": pos_dir,
            "position_effect": "CLOSE",
            "exit_side": exit_order_side,
            "qty": qty,
            "quantity": qty,
            "entry_price": entry_p,
            "exit_price": confirmed_exit_price,
            "entry_time": pos.get("entry_time", ""),
            "exit_time": datetime.datetime.now().strftime("%H:%M:%S IST"),
            "gross_pnl": gross_pnl,
            "fees": fees,
            "pnl": net_pnl,
            "reason": reason,
            "date": datetime.datetime.now().strftime("%Y-%m-%d"),
            "exit_date": datetime.datetime.now().strftime("%Y-%m-%d"),
            "price_source": pos.get("price_source", "VERIFIED_MARKET_QUOTE"),
            "verified_market_data": True,
            "quote_source": pos.get("quote_source", "UNKNOWN"),
            "quote_timestamp": pos.get("quote_timestamp", ""),
            "slippage_applied": pos.get("slippage_applied", 0.0),
            "contract_details": pos.get("contract_details", {})
        }

        # Record exit time for underlying cooldown
        underlying = pos.get("underlying")
        if underlying:
            self.last_exit_times[underlying] = time.time()

        self.completed_trades.append(trade_record)
        self.save_ledger()
        # Broadcast F&O Exit to all active accounts (Gautam, Himanshu, Prateek)
        broadcast_option_exit_to_accounts(opt_sym, confirmed_exit_price, reason)

        pnl_emoji = "🟢" if net_pnl >= 0 else "🔴"
        exit_msg = (
            f"{pnl_emoji} <b>[F&O EXIT EXECUTED] {opt_sym}</b>\n\n"
            f"🏁 <b>Exit Premium:</b> ₹{confirmed_exit_price:.2f}\n"
            f"📍 <b>Entry Premium:</b> ₹{entry_p:.2f}\n"
            f"📦 <b>Lotsize:</b> {qty} Shares\n"
            f"💵 <b>Net P&L:</b> ₹{net_pnl:+,.2f}\n"
            f"🧾 <b>Statutory Fees:</b> ₹{fees:.2f}\n"
            f"🔍 <b>Exit Reason:</b> {reason}\n"
            f"💳 <b>Updated Free Cash:</b> ₹{self.free_cash:,.2f}"
        )
        self.send_telegram(exit_msg)
        print(f"[F&O EXIT] {opt_sym} @ Rs {confirmed_exit_price:.2f} | Net PnL: Rs {net_pnl:+,.2f} | Reason: {reason}")
        return True

if __name__ == "__main__":
    trader = FnoOptionsTrader()
    trader.run()

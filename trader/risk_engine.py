#!/usr/bin/env python3
"""
Centralized Quantitative Risk Management Engine for Indian Equities.
Paper trading defaults:
- Capital: ₹1,000,000 (or configured budget)
- Max risk per trade: 1% (₹1,000 or ₹10,000 depending on config)
- Max position allocation: 40% of available cash
- Max open positions: 3
- Max daily trades: 3
- Max daily loss: ₹20,000 / configured (kill switch)
- Short selling: enabled or disabled per config
- Derivatives: disabled by policy
- Execution: paper only
"""

import math
import datetime
import sys as _sys
from pathlib import Path as _Path

_sys.path.insert(0, str(_Path(__file__).resolve().parent))
from instrument_kind import is_derivative_symbol, is_option_position


class RiskEngine:
    def __init__(self, config=None):
        self.config = config or {}
        self.starting_capital = float(self.config.get("budget", 1000000.0))
        # Support *_inr keys with fallback to *_usd
        self.max_loss_per_trade = float(self.config.get("max_loss_per_trade_inr", self.config.get("max_loss_per_trade_usd", 10000.0)))
        self.max_daily_loss = float(self.config.get("max_daily_loss_inr", self.config.get("max_daily_loss_usd", 20000.0)))
        self.max_position_pct = float(self.config.get("max_position_pct", 40.0)) / 100.0
        self.max_trades_per_day = int(self.config.get("max_trades_per_day", 10))
        self.max_orders_per_day = int(self.config.get("max_orders_per_day", 20))
        self.cash_buffer_pct = float(self.config.get("cash_buffer_pct", 10.0)) / 100.0
        self.max_portfolio_exposure_pct = float(self.config.get("max_portfolio_exposure_pct", 80.0)) / 100.0
        self.max_open_positions = int(self.config.get("max_open_positions", 3))
        self.min_reward_risk = float(self.config.get("min_reward_risk", 1.5))
        self.allow_short = bool(self.config.get("allow_short", True))
        self.allow_options = bool(self.config.get("allow_options", False))
        self.paper = bool(self.config.get("paper", True))
        self.include_unrealized_in_daily_loss = bool(self.config.get("include_unrealized_in_daily_loss", True))
        self.max_order_notional = float(self.config.get("max_order_notional", self.config.get("max_order_inr", self.starting_capital * 0.40)))

        # Slippage & Estimated Brokerage (0.05% round-trip brokerage + taxes)
        self.estimated_cost_pct = float(self.config.get("estimated_cost_pct", 0.05)) / 100.0

        # Cost-viability gate. round_trip_cost_pct is the all-in cost of entering
        # and exiting one unit, as a fraction of notional; 0.00111 is the measured
        # median on this book from CostModel. A trade must offer a reward at least
        # min_reward_cost_multiple times that cost or it is not worth taking.
        self.round_trip_cost_pct = float(
            self.config.get("round_trip_cost_pct", 0.00111))
        # Same idea for options, where the all-in round trip measured 0.608% of
        # premium notional: per-leg charges are fixed while the premium is small.
        self.option_round_trip_cost_pct = float(
            self.config.get("option_round_trip_cost_pct", 0.00608))
        self.min_reward_cost_multiple = float(
            self.config.get("min_reward_cost_multiple", 6.0))

    def evaluate_order_risk(self, symbol, side, entry_price, stop_loss, target_price,
                            available_cash, daily_realized_loss, current_trades_count,
                            current_open_positions_count, unrealized_loss=0.0,
                            existing_symbols=None, today_orders_count=0, deployed_cash=0.0):
        """
        Calculates position sizing and validates all safety constraints centrally.
        """
        # 0. Duplicate position check
        if existing_symbols:
            open_syms = set(existing_symbols.keys() if isinstance(existing_symbols, dict) else existing_symbols)
            base_target = symbol.replace(".NS", "").replace(".BO", "").replace("_BSE", "").replace("_NSE", "")
            for s in open_syms:
                s_base = s.replace(".NS", "").replace(".BO", "").replace("_BSE", "").replace("_NSE", "")
                if s == symbol or s_base == base_target:
                    return {
                        "passed": False,
                        "quantity": 0,
                        "reasons": [f"Duplicate position rejected: {symbol} is already open ({s})"]
                    }

        # 1. Daily order count limit check
        if today_orders_count >= self.max_orders_per_day:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Maximum daily orders count reached ({today_orders_count}/{self.max_orders_per_day})"]
            }

        # 2. Exchange & Blocked Ticker Verification (e.g. Block BSE)
        allow_bse = bool(self.config.get("allow_bse", False))
        blocked_exchanges = set(self.config.get("blocked_exchanges", []))
        blocked_symbols = [b.upper() for b in self.config.get("blocked", [])]
        sym_upper = symbol.upper()

        if not allow_bse or "BSE" in blocked_exchanges:
            if sym_upper.endswith("_BSE") or sym_upper.endswith(".BO"):
                return {
                    "passed": False,
                    "quantity": 0,
                    "reasons": [f"BSE exchange trading is disabled by risk policy ({symbol})"]
                }

        for b in blocked_symbols:
            if sym_upper == b:
                return {
                    "passed": False,
                    "quantity": 0,
                    "reasons": [f"Symbol {symbol} is in blocked list"]
                }

        # 3. Futures / Options / Derivatives validation
        sym_upper = symbol.upper()
        is_derivative = is_derivative_symbol(symbol)
        if is_derivative and not self.allow_options:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Derivatives trading is disabled for {symbol} (allow_options is false)"]
            }

        if side.upper() != "BUY" and not self.allow_short:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": ["Short selling disabled in configuration"]
            }

        # 2. Kill-switch check: daily loss limit reached (including unrealized losses if configured)
        effective_daily_loss = float(daily_realized_loss)
        if self.include_unrealized_in_daily_loss and unrealized_loss < 0:
            effective_daily_loss += float(unrealized_loss)

        if effective_daily_loss <= -self.max_daily_loss:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Daily loss limit reached: kill-switch triggered (Loss: -₹{abs(effective_daily_loss):,.2f} >= Limit: -₹{self.max_daily_loss:,.2f})"]
            }

        # 3. Daily trades count check
        if current_trades_count >= self.max_trades_per_day:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Maximum daily trades count reached ({current_trades_count}/{self.max_trades_per_day})"]
            }

        # 4. Maximum open positions check
        if current_open_positions_count >= self.max_open_positions:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Maximum open positions reached ({current_open_positions_count}/{self.max_open_positions})"]
            }

        # 5. Available Cash & Buffer Check
        if available_cash <= 0:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Insufficient available cash: ₹{available_cash:,.2f} is non-positive"]
            }

        ref_capital = self.starting_capital if "budget" in self.config else available_cash
        cash_buffer = ref_capital * self.cash_buffer_pct
        if available_cash <= cash_buffer:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Cash buffer constraint breached: available cash ₹{available_cash:,.2f} is below or equal to required buffer ₹{cash_buffer:,.2f} ({self.cash_buffer_pct*100:.0f}%)"]
            }

        usable_cash = available_cash - cash_buffer

        # 6. Validate stop-loss and target placement
        entry_p = float(entry_price)
        stop_p = float(stop_loss)
        target_p = float(target_price)

        if side.upper() == "BUY":
            if stop_p >= entry_p:
                return {
                    "passed": False,
                    "quantity": 0,
                    "reasons": [f"Invalid stop-loss ({stop_p:.2f}) must be strictly below entry price ({entry_p:.2f})"]
                }
            if target_p <= entry_p:
                return {
                    "passed": False,
                    "quantity": 0,
                    "reasons": [f"Invalid target price ({target_p:.2f}) must be strictly above entry price ({entry_p:.2f})"]
                }
            risk_per_share = entry_p - stop_p
            reward_per_share = target_p - entry_p
        else:
            if stop_p <= entry_p:
                return {
                    "passed": False,
                    "quantity": 0,
                    "reasons": [f"Invalid short stop-loss ({stop_p:.2f}) must be strictly above entry price ({entry_p:.2f})"]
                }
            risk_per_share = stop_p - entry_p
            reward_per_share = entry_p - target_p

        if risk_per_share <= 0:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": ["Risk per share is non-positive"]
            }

        rr_ratio = reward_per_share / max(0.001, risk_per_share)
        # Target prices are rounded to paise before they reach this gate, so the
        # reward can be understated by up to half a paise. On a low-priced stock
        # that is a large fraction of the stop distance: at entry 50.00 with a
        # 0.70% stop, risk is 0.35 and a target of 50.525 rounds to 50.52, giving
        # rr 1.49 for geometry that was constructed as exactly 1.5R. A flat 1e-4
        # tolerance rejected those valid signals. Scale the tolerance with the
        # rounding granularity instead.
        rr_tolerance = max(1e-4, 0.005 / max(0.001, risk_per_share))
        if round(rr_ratio, 2) + rr_tolerance < round(self.min_reward_risk, 2):
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Reward-to-risk ratio ({rr_ratio:.2f}) is below minimum required ({self.min_reward_risk:.2f})"]
            }

        # 6b. Cost-viability gate.
        # Measured round-trip cost on this book is ~0.111% of notional (brokerage,
        # STT on the sell leg, exchange + SEBI charges, GST, stamp duty, modelled
        # slippage). A target only 0.30% away therefore hands ~37% of the reward
        # straight to costs, which is what turned a break-even gross book into a
        # large net loss. Refuse any trade whose planned reward does not clear the
        # round trip by the configured multiple.
        # Options cost far more to round-trip as a share of notional than cash
        # equity does: measured 0.608% of premium on this book against 0.111% of
        # turnover on stock, because the per-leg charges are fixed while the
        # premium is small. Using the equity figure for an option would make this
        # gate roughly 5.7x too lenient on exactly the instrument that bled most.
        cost_pct = (self.option_round_trip_cost_pct if is_derivative
                    else self.round_trip_cost_pct)
        rt_cost_per_share = entry_p * cost_pct
        if rt_cost_per_share > 0 and reward_per_share < (
            rt_cost_per_share * self.min_reward_cost_multiple
        ):
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [
                    f"Reward ({reward_per_share:.2f}/share, "
                    f"{100*reward_per_share/entry_p:.3f}%) does not clear the "
                    f"{'option' if is_derivative else 'equity'} round-trip cost "
                    f"({rt_cost_per_share:.2f}/share, {100*cost_pct:.3f}%) by the "
                    f"required {self.min_reward_cost_multiple:.1f}x"
                ]
            }

        # 7. Position sizing formula:
        # remaining daily budget = max_daily_loss - current loss
        remaining_loss_budget = max(0.0, self.max_daily_loss - abs(min(0.0, effective_daily_loss)))
        risk_budget = min(self.max_loss_per_trade, remaining_loss_budget)

        risk_quantity = math.floor(risk_budget / risk_per_share)
        max_position_cash = usable_cash * self.max_position_pct
        cash_quantity = math.floor(max_position_cash / entry_p)

        # Portfolio exposure constraint
        max_exposure = self.starting_capital * self.max_portfolio_exposure_pct
        remaining_exposure = max(0.0, max_exposure - deployed_cash)
        exposure_quantity = math.floor(remaining_exposure / entry_p)

        # Lot sizing check for options/derivatives
        lot_size = 1
        if is_derivative or any(k in sym_upper for k in ("CE", "PE", "NIFTY", "BANKNIFTY")):
            if "BANKNIFTY" in sym_upper:
                lot_size = 15
            elif "NIFTY" in sym_upper:
                lot_size = 25

        raw_qty = min(risk_quantity, cash_quantity, exposure_quantity)
        if lot_size > 1:
            quantity = (raw_qty // lot_size) * lot_size
        else:
            quantity = raw_qty

        # Clamping to max order notional
        if (quantity * entry_p) > self.max_order_notional:
            quantity = math.floor(self.max_order_notional / entry_p)
            if lot_size > 1:
                quantity = (quantity // lot_size) * lot_size

        if quantity <= 0:
            return {
                "passed": False,
                "quantity": 0,
                "reasons": [f"Calculated risk quantity is 0 (Risk budget ₹{risk_budget:,.2f}, Risk/shr ₹{risk_per_share:.2f}, Lot size {lot_size}, Cash limit {cash_quantity})"]
            }

        allocated_capital = round(quantity * entry_p, 2)
        total_risk = round(quantity * risk_per_share, 2)

        return {
            "passed": True,
            "quantity": quantity,
            "allocated_capital": allocated_capital,
            "planned_risk": total_risk,
            "risk_per_share": round(risk_per_share, 2),
            "reward_risk": round(rr_ratio, 2),
            "reasons": ["Risk and position sizing checks passed"]
        }

    def evaluate_from_ledger(self, ledger, symbol, side, entry_price, stop_loss, target_price, current_quotes=None):
        """
        Calculates all risk state directly from the single source of truth (ledger.json).
        """
        try:
            cfg_p = Path(__file__).resolve().parent / "config.json"
            if cfg_p.exists():
                with open(cfg_p, "r", encoding="utf-8") as cf:
                    d_cfg = json.load(cf)
                    if "max_trades_per_day" in d_cfg:
                        self.max_trades_per_day = int(d_cfg["max_trades_per_day"])
                    if "max_orders_per_day" in d_cfg:
                        self.max_orders_per_day = int(d_cfg["max_orders_per_day"])
        except Exception:
            pass

        starting_cap = float(ledger.get("starting_capital", self.starting_capital))
        open_positions = ledger.get("open_positions", [])
        deployed_cash = float(ledger.get("deployed_cash", 0.0))
        realized_pnl = float(ledger.get("realized_pnl", 0.0))
        free_cash = float(ledger.get("free_cash", starting_cap - deployed_cash + realized_pnl))

        # Filter today's trades
        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        trade_history = ledger.get("trade_history", [])
        today_trades = [
            t for t in trade_history
            if t.get("date") == today_str or t.get("exit_date") == today_str
        ]
        daily_realized_loss = sum(float(t.get("pnl", 0.0)) for t in today_trades)

        # Separate Cash Equity vs F&O Option positions so F&O trades don't starve Equity signals
        is_option_order = is_derivative_symbol(symbol)
        _is_option_pos = is_option_position

        relevant_open_positions = [
            p for p in open_positions if _is_option_pos(p) == is_option_order
        ]
        relevant_today_trades = [
            t for t in today_trades if _is_option_pos(t) == is_option_order
        ]

        # Unrealized PnL calculation
        unrealized_pnl = 0.0
        if current_quotes:
            for pos in open_positions:
                s = pos.get("symbol")
                if s in current_quotes:
                    curr_p = float(current_quotes[s])
                    ent_p = float(pos.get("entry_price", curr_p))
                    q = int(pos.get("qty", pos.get("quantity", 0)))
                    pos_side = pos.get("side", "BUY")
                    pnl = (curr_p - ent_p) * q if pos_side == "BUY" else (ent_p - curr_p) * q
                    unrealized_pnl += pnl

        existing_symbols = [p.get("symbol") for p in relevant_open_positions]

        orders_list = ledger.get("orders", [])
        today_orders = [o for o in orders_list if str(o.get("created_at", "")).startswith(today_str)]
        today_orders_count = max(len(today_orders), len(relevant_today_trades))

        return self.evaluate_order_risk(
            symbol=symbol,
            side=side,
            entry_price=entry_price,
            stop_loss=stop_loss,
            target_price=target_price,
            available_cash=free_cash,
            daily_realized_loss=daily_realized_loss,
            current_trades_count=len(relevant_today_trades) + len(relevant_open_positions),
            current_open_positions_count=len(relevant_open_positions),
            unrealized_loss=min(0.0, unrealized_pnl),
            existing_symbols=existing_symbols,
            today_orders_count=today_orders_count,
            deployed_cash=deployed_cash
        )

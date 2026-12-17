"""
Multi-Account Manager for Day Trader Pro V2.
Manages isolated paper portfolios, ledgers, daily risk states, and targeted Telegram notifications
for Gautam, Himanshu, and Prateek.
"""

import os
import json
import time
import datetime
from pathlib import Path
from typing import Dict, Any, List, Optional

import telegram_bot
from cost_model import CostModel
from order_manager import OrderManager, OrderState
from risk_engine import RiskEngine
from ledger_transaction import locked_ledger_transaction

BASE_DIR = Path(__file__).resolve().parent.parent
ACCOUNTS_PATH = BASE_DIR / "trader" / "accounts.json"
CONFIG_PATH = BASE_DIR / "trader" / "config.json"

class AccountPortfolio:
    def __init__(self, account_id: str, info: Dict[str, Any]):
        self.account_id = account_id
        self.name = info.get("name", account_id.capitalize())
        self.capital = float(info.get("capital", 1000000.0))
        self.telegram_chat_id = info.get("telegram_chat_id")
        self.watchlist = [s.upper() for s in info.get("watchlist", [])]
        self.ledger_file = BASE_DIR / "trader" / info.get("ledger_file", f"ledger_{account_id}.json")
        self.risk_state_file = BASE_DIR / "trader" / info.get("risk_state_file", f"daily_risk_{account_id}.json")
        self.order_manager = OrderManager()
        self.open_positions: Dict[str, Dict[str, Any]] = {}
        self.trade_history: List[Dict[str, Any]] = []
        self.free_cash = self.capital
        self.deployed_cash = 0.0
        self.realized_pnl = 0.0
        self.load_ledger()

    def load_ledger(self):
        if self.ledger_file.exists():
            try:
                with open(self.ledger_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    self.free_cash = float(data.get("free_cash", self.capital))
                    self.deployed_cash = float(data.get("deployed_cash", 0.0))
                    self.realized_pnl = float(data.get("realized_pnl", 0.0))
                    self.trade_history = data.get("trade_history", [])
                    self.open_positions.clear()
                    for p in data.get("open_positions", []):
                        self.open_positions[p["symbol"]] = dict(p)
            except Exception as e:
                print(f"[ACCOUNT {self.name}] Ledger load error: {e}")

    def save_ledger(self):
        try:
            current_data = {}
            if self.ledger_file.exists():
                with open(self.ledger_file, "r", encoding="utf-8") as f:
                    current_data = json.load(f)
            current_data["open_positions"] = list(self.open_positions.values())
            current_data["free_cash"] = round(self.free_cash, 2)
            current_data["deployed_cash"] = round(self.deployed_cash, 2)
            current_data["realized_pnl"] = round(self.realized_pnl, 2)
            current_data["trade_history"] = self.trade_history
            with open(self.ledger_file, "w", encoding="utf-8") as f:
                json.dump(current_data, f, indent=2)
        except Exception as e:
            print(f"[ACCOUNT {self.name}] Ledger save error: {e}")

    def send_telegram(self, text: str):
        if self.telegram_chat_id:
            try:
                telegram_bot.send_telegram_message(text, chat_id=self.telegram_chat_id)
            except Exception as e:
                print(f"[TELEGRAM ERROR {self.name}] {e}")


class MultiAccountManager:
    def __init__(self, cost_model: Optional[CostModel] = None):
        self.cost_model = cost_model or CostModel()
        self.accounts: Dict[str, AccountPortfolio] = {}
        self.load_accounts()

    def load_accounts(self):
        if not ACCOUNTS_PATH.exists():
            return
        try:
            with open(ACCOUNTS_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            for acc_id, info in data.get("accounts", {}).items():
                self.accounts[acc_id] = AccountPortfolio(acc_id, info)
        except Exception as e:
            print(f"[MULTI-ACCOUNT INIT ERROR] {e}")

    def get_account(self, acc_id: str) -> Optional[AccountPortfolio]:
        self.load_accounts()
        return self.accounts.get(acc_id)

    def get_all_accounts(self) -> List[AccountPortfolio]:
        self.load_accounts()
        return list(self.accounts.values())

    def _load_config(self) -> Dict[str, Any]:
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            return {}

    def _size_for_account(self, acc: "AccountPortfolio", symbol: str, side: str,
                          price: float, stop_loss: float,
                          target_price: float) -> tuple:
        """
        Returns (quantity, reason) for one account, sized by the shared RiskEngine
        from that account's live ledger, so max_loss_per_trade, daily loss budget,
        exposure caps and the cost-viability gate all apply to it.
        """
        cfg = dict(self._load_config())
        cfg["budget"] = acc.capital

        try:
            with open(acc.ledger_file, "r", encoding="utf-8") as f:
                led = json.load(f)
        except Exception:
            led = {}

        today_str = datetime.datetime.now().strftime("%Y-%m-%d")
        history = led.get("trade_history", [])
        today_trades = [t for t in history
                        if t.get("date") == today_str or t.get("exit_date") == today_str]
        open_list = led.get("open_positions", [])
        deployed = sum(float(p.get("entry_price", 0.0))
                       * float(p.get("qty", p.get("quantity", 0)))
                       for p in open_list)
        realized = float(led.get("realized_pnl", 0.0))
        free_cash = float(led.get("free_cash", acc.capital))

        engine = RiskEngine(cfg)
        verdict = engine.evaluate_order_risk(
            symbol=symbol,
            side=side,
            entry_price=price,
            stop_loss=stop_loss,
            target_price=target_price,
            available_cash=free_cash,
            daily_realized_loss=sum(float(t.get("pnl", 0.0)) for t in today_trades),
            current_trades_count=len(today_trades),
            current_open_positions_count=len(open_list),
            unrealized_loss=0.0,
            existing_symbols=[p.get("symbol") for p in open_list],
            today_orders_count=len(today_trades) + len(open_list),
            deployed_cash=deployed,
        )
        if not verdict.get("passed"):
            return 0, "; ".join(verdict.get("reasons", ["risk engine rejected"]))
        qty = int(verdict.get("quantity", 0))
        if qty <= 0:
            return 0, "risk engine sized 0"
        return qty, (f"risk-sized {qty} @ planned risk "
                     f"Rs {verdict.get('planned_risk', 0):,.2f} "
                     f"(realized so far Rs {realized:,.2f})")

    def execute_entry_for_all(
        self,
        symbol: str,
        side: str,
        price: float,
        stop_loss: float,
        target_price: float,
        strategy_name: str,
        base_qty: int = None
    ) -> List[Dict[str, Any]]:
        """
        base_qty is deprecated and ignored. Quantity is sized per account by the
        shared RiskEngine from that account's own ledger state, so every account
        risks the same rupee amount per trade.

        The previous fixed base_qty=100 meant risk per trade scaled with share
        price instead of with the stop distance: 100 shares of TATASTEEL risked
        ~Rs 73 while 100 shares of LT risked ~Rs 1,922 on the identical signal, so
        the book was dominated by whichever expensive name happened to trigger,
        and max_loss_per_trade was never enforced for these accounts at all.
        """
        self.load_accounts()
        results = []
        if base_qty is not None:
            print("[MULTI-ACCOUNT] base_qty is deprecated and ignored; "
                  "sizing comes from RiskEngine per account.")

        for acc_id, acc in self.accounts.items():
            if acc_id in ("gautam", "fno"):
                continue  # Gautam handled by primary trader; fno isolated to F&O desk

            # Dedicated Watchlist Filter: Only trade symbols configured for this person!
            if acc.watchlist and symbol.upper() not in acc.watchlist:
                continue

            if symbol in acc.open_positions:
                continue

            # Enforce max_trades_per_day limit
            today_str = datetime.datetime.now().strftime("%Y-%m-%d")
            cfg_file = BASE_DIR / "trader" / "config.json"
            max_trades = 30
            if cfg_file.exists():
                try:
                    with open(cfg_file, "r", encoding="utf-8") as cf:
                        max_trades = int(json.load(cf).get("max_trades_per_day", 30))
                except Exception:
                    pass

            # Size this account's order from its OWN ledger state, using the same
            # RiskEngine that governs the primary account.
            sized_qty, size_reason = self._size_for_account(
                acc, symbol, side, price, stop_loss, target_price
            )
            if sized_qty <= 0:
                print(f"[TRADE BLOCKED - {acc.name}] {symbol}: {size_reason}")
                continue

            required_cash = round(price * sized_qty, 2)
            order_id = f"ORD-{acc_id[:3].upper()}-{int(time.time() * 1000)}-{symbol}"
            pos_id = f"POS-{acc_id[:3].upper()}-{int(time.time() * 1000)}-{symbol}"

            pos_record = {
                "id": pos_id,
                "order_id": order_id,
                "symbol": symbol,
                "side": side,
                "quantity": sized_qty,
                "qty": sized_qty,
                "entry_price": price,
                "amount": required_cash,
                "invested": required_cash,
                "sl_price": stop_loss,
                "target_price": target_price,
                "strategy_name": strategy_name,
                "entry_time": time.strftime("%H:%M"),
                "status": "OPEN"
            }

            def _apply_entry(led_data):
                today_trades = [t for t in led_data.get("trade_history", []) if t.get("date") == today_str or t.get("exit_date") == today_str]
                acc_open = led_data.get("open_positions", [])
                if any(p.get("symbol") == symbol for p in acc_open):
                    return False
                if len(today_trades) + len(acc_open) >= max_trades:
                    print(f"[TRADE BLOCKED - {acc.name}] Daily trade limit reached ({len(today_trades) + len(acc_open)}/{max_trades})")
                    return False
                cur_free = float(led_data.get("free_cash", acc.capital))
                if cur_free < required_cash:
                    print(f"[TRADE BLOCKED - {acc.name}] Insufficient cash for {symbol} (Need Rs {required_cash:,.2f}, have Rs {cur_free:,.2f})")
                    return False
                acc_open.append(pos_record)
                led_data["open_positions"] = acc_open
                led_data["deployed_cash"] = round(float(led_data.get("deployed_cash", 0.0)) + required_cash, 2)
                led_data["free_cash"] = round(cur_free - required_cash, 2)
                led_data["last_updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
                return True

            if not locked_ledger_transaction(acc.ledger_file, _apply_entry):
                continue

            acc.open_positions[symbol] = pos_record

            # Send targeted Telegram message ONLY to this user
            msg = (
                f"🚀 <b>ENTRY EXECUTED [{acc.name}]</b>\n\n"
                f"📈 <b>Stock:</b> {symbol} ({side})\n"
                f"💰 <b>Price:</b> ₹{price:.2f}\n"
                f"📦 <b>Qty:</b> {sized_qty}\n"
                f"🎯 <b>Target:</b> ₹{target_price:.2f}\n"
                f"🛑 <b>Stop Loss:</b> ₹{stop_loss:.2f}\n"
                f"🧠 <b>Strategy:</b> {strategy_name}"
            )
            acc.send_telegram(msg)
            results.append({"account": acc.name, "pos": pos_record})

        return results

    def execute_exit_for_all(
        self,
        symbol: str,
        exit_price: float,
        exit_reason: str,
        exchange: str = "NSE"
    ) -> List[Dict[str, Any]]:
        self.load_accounts()
        results = []

        for acc_id, acc in self.accounts.items():
            if acc_id in ("gautam", "fno"):
                continue  # Gautam handled by primary trader; fno isolated to F&O desk

            res_holder = {}
            def _apply_exit(led_data):
                open_list = led_data.get("open_positions", [])
                pos_idx = next((i for i, p in enumerate(open_list) if p.get("symbol") == symbol), None)
                if pos_idx is None:
                    return None
                pos = open_list.pop(pos_idx)
                side = str(pos.get("side", "BUY")).upper()
                qty = int(pos.get("quantity", pos.get("qty", 1)))
                entry_price = float(pos.get("entry_price", exit_price))
                is_short = (side == "SELL")

                roundtrip = self.cost_model.calculate_roundtrip_cost(
                    entry_side=side,
                    entry_price=entry_price,
                    exit_price=exit_price,
                    qty=qty,
                    exchange=exchange
                )
                gross_pnl = roundtrip["gross_pnl"]
                fees = roundtrip["total_costs"]
                net_pnl = roundtrip["net_pnl"]

                trade_record = {
                    "id": pos.get("id", f"POS-{int(time.time()*1000)}-{symbol}"),
                    "symbol": symbol,
                    "side": side,
                    "qty": qty,
                    "quantity": qty,
                    "entry_price": entry_price,
                    "exit_price": exit_price,
                    "entry_time": pos.get("entry_time", ""),
                    "exit_time": time.strftime("%H:%M:%S IST"),
                    "gross_pnl": round(gross_pnl, 2),
                    "fees": round(fees, 2),
                    "pnl": round(net_pnl, 2),
                    "reason": exit_reason,
                    "date": time.strftime("%Y-%m-%d"),
                    "exit_date": time.strftime("%Y-%m-%d")
                }

                led_data.setdefault("trade_history", []).append(trade_record)
                led_data["open_positions"] = open_list
                notional_amt = round(entry_price * qty, 2)
                init_cap = float(led_data.get("initial_capital", led_data.get("starting_capital", acc.capital)))
                new_realized = round(float(led_data.get("realized_pnl", 0.0)) + net_pnl, 2)
                new_deployed = round(sum(float(p.get("entry_price", 0.0)) * float(p.get("qty", p.get("quantity", 0))) for p in open_list), 2)
                led_data["realized_pnl"] = new_realized
                led_data["deployed_cash"] = new_deployed
                led_data["free_cash"] = round(init_cap + new_realized - new_deployed, 2)
                led_data["last_updated"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S IST")
                res_holder["trade"] = trade_record
                res_holder["net_pnl"] = net_pnl
                res_holder["side"] = side
                res_holder["realized_pnl"] = new_realized
                return trade_record

            trade_record = locked_ledger_transaction(acc.ledger_file, _apply_exit)
            if not trade_record:
                continue

            acc.open_positions.pop(symbol, None)
            net_pnl = res_holder["net_pnl"]
            side = res_holder["side"]
            new_realized = res_holder["realized_pnl"]

            pnl_emoji = "🟢" if net_pnl >= 0 else "🔴"
            exit_msg = (
                f"{pnl_emoji} <b>EXIT EXECUTED [{acc.name}]</b>\n\n"
                f"📉 <b>Stock:</b> {symbol} ({side})\n"
                f"🏁 <b>Exit Price:</b> ₹{exit_price:.2f}\n"
                f"💡 <b>Reason:</b> {exit_reason}\n"
                f"💵 <b>Net P&L:</b> ₹{net_pnl:+,.2f}\n"
                f"📊 <b>Realized Today:</b> ₹{new_realized:+,.2f}"
            )
            acc.send_telegram(exit_msg)
            results.append({"account": acc.name, "trade": trade_record})

        return results


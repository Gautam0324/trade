"""
Unit & Regression Tests for Day Trader Pro V4.0 - Dual Direction Options Trading Engine.
Validates:
1. BUY CALL (CE) - Bullish: Profit when premium rises, loss when premium falls.
2. BUY PUT (PE) - Bearish: Profit when premium rises, loss when premium falls.
3. SELL CALL (CE) - Bearish: Profit when premium falls, loss when premium rises.
4. SELL PUT (PE) - Bullish: Profit when premium falls, loss when premium rises.
5. Exit order side reversal:
   - BUY positions exit with SELL order.
   - SELL positions exit with BUY order.
   - Accidental position flips strictly prevented.
6. Margin requirement calculation & pre-trade risk enforcement:
   - Option buying requires premium * quantity.
   - Option selling requires SPAN + Exposure margin floor.
   - Margin rejection occurs when free cash is insufficient.
7. DualDirectionStrategyEngine 4-way signal resolution:
   - Strong bull -> BUY CE (or SELL PE in high IV)
   - Strong bear -> BUY PE (or SELL CE in high IV)
   - Counter-trend guards.
"""

import unittest
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
sys.path.insert(0, str(BASE_DIR / "trader"))

import pytest
from trader.fno.pnl_engine import OptionsPnLEngine
from trader.fno.margin_calculator import OptionMarginCalculator
from trader.fno.strategy_engine import DualDirectionStrategyEngine, OptionSignal


class TestFnoV4BuySellEngine(unittest.TestCase):

    def setUp(self):
        self.symbol_ce = "NIFTY26NOV2624500CE"
        self.symbol_pe = "NIFTY26NOV2624500PE"
        self.qty = 65  # 1 lot of NIFTY

    # -------------------------------------------------------------
    # 1. BUY CALL (CE) Tests
    # -------------------------------------------------------------
    def test_buy_call_profit_when_premium_rises(self):
        """BUY CE: Entry @ 100, Exit @ 150 -> Gross PnL = +50 * 65 = +3250."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_ce,
            side="BUY",
            entry_price=100.0,
            current_or_exit_price=150.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, 3250.0)
        self.assertTrue(breakdown.net_pnl > 3100.0)
        self.assertTrue(breakdown.is_profit)
        self.assertEqual(breakdown.side, "BUY")
        self.assertEqual(breakdown.option_type, "CE")

    def test_buy_call_loss_when_premium_falls(self):
        """BUY CE: Entry @ 100, Exit @ 80 -> Gross PnL = -20 * 65 = -1300."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_ce,
            side="BUY",
            entry_price=100.0,
            current_or_exit_price=80.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, -1300.0)
        self.assertTrue(breakdown.net_pnl < -1300.0)
        self.assertFalse(breakdown.is_profit)

    # -------------------------------------------------------------
    # 2. BUY PUT (PE) Tests
    # -------------------------------------------------------------
    def test_buy_put_profit_when_premium_rises(self):
        """BUY PE: Entry @ 100, Exit @ 140 -> Gross PnL = +40 * 65 = +2600."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_pe,
            side="BUY",
            entry_price=100.0,
            current_or_exit_price=140.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, 2600.0)
        self.assertTrue(breakdown.net_pnl > 2500.0)
        self.assertTrue(breakdown.is_profit)
        self.assertEqual(breakdown.side, "BUY")
        self.assertEqual(breakdown.option_type, "PE")

    def test_buy_put_loss_when_premium_falls(self):
        """BUY PE: Entry @ 100, Exit @ 75 -> Gross PnL = -25 * 65 = -1625."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_pe,
            side="BUY",
            entry_price=100.0,
            current_or_exit_price=75.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, -1625.0)
        self.assertTrue(breakdown.net_pnl < -1625.0)
        self.assertFalse(breakdown.is_profit)

    # -------------------------------------------------------------
    # 3. SELL CALL (CE) Tests
    # -------------------------------------------------------------
    def test_sell_call_profit_when_premium_falls(self):
        """SELL CE: Entry @ 100, Exit @ 50 (decay) -> Gross PnL = (100 - 50) * 65 = +3250."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_ce,
            side="SELL",
            entry_price=100.0,
            current_or_exit_price=50.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, 3250.0)
        self.assertTrue(breakdown.net_pnl > 3100.0)
        self.assertTrue(breakdown.is_profit)
        self.assertEqual(breakdown.side, "SELL")
        self.assertEqual(breakdown.option_type, "CE")

    def test_sell_call_loss_when_premium_rises(self):
        """SELL CE: Entry @ 100, Exit @ 150 (adverse expansion) -> Gross PnL = (100 - 150) * 65 = -3250."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_ce,
            side="SELL",
            entry_price=100.0,
            current_or_exit_price=150.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, -3250.0)
        self.assertTrue(breakdown.net_pnl < -3250.0)
        self.assertFalse(breakdown.is_profit)

    # -------------------------------------------------------------
    # 4. SELL PUT (PE) Tests
    # -------------------------------------------------------------
    def test_sell_put_profit_when_premium_falls(self):
        """SELL PE: Entry @ 100, Exit @ 40 (decay) -> Gross PnL = (100 - 40) * 65 = +3900."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_pe,
            side="SELL",
            entry_price=100.0,
            current_or_exit_price=40.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, 3900.0)
        self.assertTrue(breakdown.net_pnl > 3750.0)
        self.assertTrue(breakdown.is_profit)
        self.assertEqual(breakdown.side, "SELL")
        self.assertEqual(breakdown.option_type, "PE")

    def test_sell_put_loss_when_premium_rises(self):
        """SELL PE: Entry @ 100, Exit @ 160 (crash expansion) -> Gross PnL = (100 - 160) * 65 = -3900."""
        breakdown = OptionsPnLEngine.calculate_pnl(
            symbol=self.symbol_pe,
            side="SELL",
            entry_price=100.0,
            current_or_exit_price=160.0,
            qty=self.qty,
            is_closed=True
        )
        self.assertEqual(breakdown.gross_pnl, -3900.0)
        self.assertTrue(breakdown.net_pnl < -3900.0)
        self.assertFalse(breakdown.is_profit)

    # -------------------------------------------------------------
    # 5. Margin Calculator & Pre-Trade Risk Tests
    # -------------------------------------------------------------
    def test_option_buying_requires_only_premium_cash(self):
        """BUY CE requires exact cash = premium * qty."""
        margin_info = OptionMarginCalculator.calculate_margin(
            action="BUY",
            option_type="CE",
            underlying="NIFTY",
            strike=24500.0,
            spot_price=24500.0,
            premium=100.0,
            qty=self.qty
        )
        self.assertEqual(margin_info["total_funds_needed"], 6500.0)
        self.assertEqual(margin_info["margin_required"], 0.0)
        self.assertFalse(margin_info["is_margin_trade"])

    def test_option_selling_requires_span_exposure_margin(self):
        """SELL CE requires SPAN+Exposure floor (~Rs 1.1L for NIFTY)."""
        margin_info = OptionMarginCalculator.calculate_margin(
            action="SELL",
            option_type="CE",
            underlying="NIFTY",
            strike=24500.0,
            spot_price=24500.0,
            premium=100.0,
            qty=self.qty
        )
        self.assertTrue(margin_info["total_funds_needed"] >= 110000.0)
        self.assertTrue(margin_info["is_margin_trade"])
        self.assertEqual(margin_info["position_direction"], "SHORT")

    def test_margin_validation_rejects_insufficient_cash(self):
        """Pre-trade gate rejects sell order if free cash < margin requirement."""
        can_place, reason, meta = OptionMarginCalculator.validate_order_margin(
            action="SELL",
            option_type="PE",
            underlying="NIFTY",
            strike=24500.0,
            spot_price=24500.0,
            premium=100.0,
            qty=self.qty,
            free_cash=50000.0  # Only 50k available, need ~1.1L
        )
        self.assertFalse(can_place)
        self.assertIn("Insufficient funds", reason)

    def test_margin_validation_admits_sufficient_cash(self):
        """Pre-trade gate admits sell order when free cash >= margin requirement."""
        can_place, reason, meta = OptionMarginCalculator.validate_order_margin(
            action="SELL",
            option_type="PE",
            underlying="NIFTY",
            strike=24500.0,
            spot_price=24500.0,
            premium=100.0,
            qty=self.qty,
            free_cash=200000.0  # 2L available
        )
        self.assertTrue(can_place)
        self.assertEqual(reason, "MARGIN_OK")

    # -------------------------------------------------------------
    # 6. Dual-Direction Strategy Signal Generator Tests
    # -------------------------------------------------------------
    def test_strong_bull_trend_generates_buy_ce(self):
        """Strong Bull trend + Bull regime generates BUY CE."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24550.0,
            day_open=24500.0,
            st_dir=1,
            ema5=24545.0,
            ema9=24535.0,
            ema33=24510.0,
            trading_mode="BUY_AND_SELL",
            iv_rank=25.0
        )
        self.assertTrue(sig.should_trade)
        self.assertEqual(sig.action, "BUY")
        self.assertEqual(sig.option_type, "CE")
        self.assertEqual(sig.strategy_name, "BUY_CE")
        self.assertEqual(sig.market_bias, "BULLISH")

    def test_strong_bear_trend_generates_buy_pe(self):
        """Strong Bear trend + Bear regime generates BUY PE."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24450.0,
            day_open=24500.0,
            st_dir=-1,
            ema5=24455.0,
            ema9=24465.0,
            ema33=24490.0,
            trading_mode="BUY_AND_SELL",
            iv_rank=25.0
        )
        self.assertTrue(sig.should_trade)
        self.assertEqual(sig.action, "BUY")
        self.assertEqual(sig.option_type, "PE")
        self.assertEqual(sig.strategy_name, "BUY_PE")
        self.assertEqual(sig.market_bias, "BEARISH")

    def test_bull_trend_with_high_iv_generates_sell_pe(self):
        """Bull trend + High IV rank favors SELL PE (theta decay / Put Wall defense)."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24550.0,
            day_open=24500.0,
            st_dir=1,
            ema5=24545.0,
            ema9=24535.0,
            ema33=24510.0,
            trading_mode="BUY_AND_SELL",
            iv_rank=65.0
        )
        self.assertTrue(sig.should_trade)
        self.assertEqual(sig.action, "SELL")
        self.assertEqual(sig.option_type, "PE")
        self.assertEqual(sig.strategy_name, "SELL_PE")

    def test_bear_trend_with_high_iv_generates_sell_ce(self):
        """Bear trend + High IV rank favors SELL CE (theta decay / Call Wall rejection)."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24450.0,
            day_open=24500.0,
            st_dir=-1,
            ema5=24455.0,
            ema9=24465.0,
            ema33=24490.0,
            trading_mode="BUY_AND_SELL",
            iv_rank=65.0
        )
        self.assertTrue(sig.should_trade)
        self.assertEqual(sig.action, "SELL")
        self.assertEqual(sig.option_type, "CE")
        self.assertEqual(sig.strategy_name, "SELL_CE")

    def test_counter_trend_in_bull_run_blocked(self):
        """Supertrend bearish (-1) but Spot >= DayOpen -> Counter-trend trade strictly blocked."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24550.0,
            day_open=24500.0,
            st_dir=-1,
            ema5=24540.0,
            ema9=24545.0,
            ema33=24520.0,
            trading_mode="BUY_AND_SELL"
        )
        self.assertFalse(sig.should_trade)
        self.assertIn("Counter-trend trade blocked", sig.reason)

    def test_calculate_option_costs_sell_side_no_swap_bug(self):
        """Regression: calculate_option_costs(entry, exit, qty, side='SELL') must NOT swap entry and exit."""
        from trader.fno_trader import calculate_option_costs
        # Short SL Hit: Entry 26.25, Exit 30.70, Qty 650 -> Gross Loss = -2892.50
        loss_res = calculate_option_costs(26.25, 30.70, 650, side="SELL")
        self.assertEqual(loss_res["gross_pnl"], -2892.50)
        self.assertLess(loss_res["net_pnl"], -2892.50)

        # Short Target Hit: Entry 91.95, Exit 70.80, Qty 175 -> Gross Profit = +3701.25
        win_res = calculate_option_costs(91.95, 70.80, 175, side="SELL")
        self.assertEqual(win_res["gross_pnl"], 3701.25)
        self.assertGreater(win_res["net_pnl"], 3600.0)

    def test_equity_risk_engine_not_blocked_by_open_fno_options(self):
        """Regression: Open F&O options must NOT starve Cash Equity max_open_positions (3)."""
        from trader.risk_engine import RiskEngine
        re_eng = RiskEngine({"budget": 1000000.0, "max_open_positions": 3})
        fake_ledger = {
            "starting_capital": 1000000.0,
            "free_cash": 900000.0,
            "deployed_cash": 60000.0,
            "realized_pnl": 0.0,
            "open_positions": [
                {"symbol": "BSE26DEC4150CE", "option_type": "CE", "qty": 200, "entry_price": 100.0, "side": "BUY"},
                {"symbol": "AXISBANK29DEC261420CE", "option_type": "CE", "qty": 625, "entry_price": 36.0, "side": "BUY"},
                {"symbol": "RELIANCE29DEC261380CE", "option_type": "CE", "qty": 500, "entry_price": 40.0, "side": "BUY"},
            ],
            "trade_history": []
        }
        res = re_eng.evaluate_from_ledger(
            ledger=fake_ledger,
            symbol="TCS",
            side="BUY",
            entry_price=2590.0,
            stop_loss=2570.0,
            target_price=2620.0
        )
        self.assertTrue(res["passed"], f"Expected Equity BUY to pass despite 3 F&O positions, got: {res['reasons']}")

    def test_weak_call_wall_sell_ce_blocked_without_ema_alignment(self):
        """Regression: Call Wall Sell CE requires st_dir == -1 AND ema5 < ema9."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=860.0,
            day_open=865.0,
            st_dir=-1,
            ema5=862.0,    # EMA5 >= EMA9 (not aligned bearish)
            ema9=861.0,
            ema33=864.0,
            trading_mode="BUY_AND_SELL",
            call_wall=870.0
        )
        self.assertFalse(sig.should_trade)

    def test_nifty_bull_run_blocks_stock_put_buying(self):
        """Directional intelligence: Broader NIFTY 50 Bull Run vetoes BUY PE on minor stock dip."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=1140.0,
            day_open=1145.0,
            st_dir=-1,
            ema5=1141.0,
            ema9=1143.0,
            ema33=1146.0,
            trading_mode="BUY_AND_SELL",
            vwap=1144.0,
            adx=24.0,
            plus_di=14.0,
            minus_di=28.0,
            rsi=42.0,
            prev_close=1142.0,
            benchmark_bias="BULLISH"
        )
        self.assertFalse(sig.should_trade)
        self.assertIn("NIFTY 50 is in Bull Run", sig.reason)

    def test_low_adx_chop_blocks_option_buying(self):
        """Directional intelligence: Sideways low-ADX (<18) market blocks BUY CE / BUY PE and favors SELL or NO_TRADE."""
        # In BUY_ONLY mode, low ADX (<18) blocks option buying completely
        sig_buy_only = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24550.0,
            day_open=24500.0,
            st_dir=1,
            ema5=24545.0,
            ema9=24535.0,
            ema33=24510.0,
            trading_mode="BUY_ONLY",
            vwap=24520.0,
            adx=13.5,
            plus_di=20.0,
            minus_di=18.0,
            rsi=58.0,
            benchmark_bias="BULLISH"
        )
        self.assertFalse(sig_buy_only.should_trade)
        self.assertIn("Sideways market", sig_buy_only.reason)

        # In BUY_AND_SELL mode, low ADX avoids option buying (never emits BUY) and switches to SELL PE
        sig_dual = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=24550.0,
            day_open=24500.0,
            st_dir=1,
            ema5=24545.0,
            ema9=24535.0,
            ema33=24510.0,
            trading_mode="BUY_AND_SELL",
            vwap=24520.0,
            adx=13.5,
            plus_di=20.0,
            minus_di=18.0,
            rsi=58.0,
            benchmark_bias="BULLISH"
        )
        self.assertNotEqual(sig_dual.action, "BUY")
        self.assertEqual(sig_dual.strategy_name, "SELL_PE")

    def test_below_vwap_blocks_buy_ce(self):
        """Directional intelligence: Price below VWAP blocks BUY CE even on brief bounce."""
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=1375.0,
            day_open=1370.0,
            st_dir=1,
            ema5=1374.0,
            ema9=1372.0,
            ema33=1368.0,
            trading_mode="BUY_AND_SELL",
            vwap=1382.0,  # Spot is below institutional VWAP
            adx=25.0,
            plus_di=28.0,
            minus_di=14.0,
            rsi=58.0,
            benchmark_bias="BULLISH"
        )
        self.assertFalse(sig.should_trade)

    def test_5m_trend_invalidation_exit_on_reverse_wave(self):
        """F&O Exit: When 5m Supertrend + VWAP flip opposite after >=10m hold, cut losing option early."""
        from unittest.mock import patch
        import datetime
        from trader import fno_trader

        t = fno_trader.FnoOptionsTrader()
        entry_t = (datetime.datetime.now() - datetime.timedelta(minutes=20)).strftime("%H:%M")
        pos = {
            "symbol": "RELIANCE29DEC261340CE",
            "token": "12345",
            "qty": 500,
            "entry_price": 43.55,
            "current_price": 46.40,
            "sl_price": 50.08,
            "target_price": 30.49,
            "side": "SELL",
            "position_direction": "SHORT",
            "option_type": "CE",
            "entry_time": entry_t,
            "exchange": "NFO"
        }
        t.open_positions = {"RELIANCE29DEC261340CE": pos}
        with patch.object(t, "fetch_option_quote", return_value={"ltp": 46.40, "quote_source": "MOCK", "quote_timestamp": "NOW"}), \
             patch.object(t, "save_ledger"), \
             patch("trader.fno_trader.update_open_option_on_all_ledgers"), \
             patch.object(t, "exit_position", return_value=True) as mock_exit:
            # 5m bar closes with ST Bullish (+1) and Spot (1350) > VWAP (1345) against SELL CE
            t.evaluate_option_exit(pos, current_spot=1350.0, st_dir=1, vwap_val=1345.0, is_new_5m_bar=True)
            mock_exit.assert_called_once()
            self.assertIn("5m Trend Invalidation", mock_exit.call_args[0][1])

    def test_live_fno_mode_uses_buy_only_and_wall_proximity_required(self):
        """Regression: Live F&O desk must use BUY_ONLY (Bull->BUY CE, Bear->BUY PE) and ignore distant OI walls."""
        from trader import fno_trader
        self.assertEqual(fno_trader.FNO_TRADING_MODE, "BUY_ONLY")

        # Distant call_wall (1400 when spot is 1342 -> 4.3% away) must NOT trigger SELL_CE fallback
        sig = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=1342.0,
            day_open=1348.0,
            st_dir=-1,
            ema5=1341.0,
            ema9=1343.0,
            ema33=1342.5,  # ema9 > ema33 -> strong_bear_momentum False, isolates Call Wall branch
            trading_mode="BUY_AND_SELL",
            call_wall=1400.0
        )
        self.assertFalse(sig.should_trade)

    def test_buy_pe_requires_adx_24_and_02pct_below_day_open(self):
        """Weak shallow dips (ADX 20 or <0.2% below open) must NOT trigger BUY_PE."""
        sig_weak_adx = DualDirectionStrategyEngine.evaluate_market_condition(
            spot_price=1640.0,
            day_open=1650.0,
            st_dir=-1,
            ema5=1642.0,
            ema9=1645.0,
            ema33=1649.0,
            trading_mode="BUY_ONLY",
            adx=20.5,
            rsi=42.0
        )
        self.assertFalse(sig_weak_adx.should_trade)

    def test_live_fno_exit_skips_market_order_when_broker_sl_already_complete(self):
        """Live exit safety: if broker SL order already COMPLETE, do NOT submit duplicate market exit."""
        from unittest.mock import patch, MagicMock
        from trader import fno_trader
        t = fno_trader.FnoOptionsTrader()
        t.broker_adapter = MagicMock()
        t.broker_adapter.is_live.return_value = True
        t.broker_adapter.get_order_status.return_value = {"status": "COMPLETE", "fill_price": 17.20}
        pos = {
            "symbol": "SBIN29DEC261120PE", "token": "999", "qty": 750,
            "entry_price": 20.40, "current_price": 17.20, "side": "BUY",
            "position_direction": "LONG", "option_type": "PE", "exchange": "NFO",
            "broker_sl_order_id": "SL-123", "entry_time": "10:36"
        }
        t.open_positions = {"SBIN29DEC261120PE": pos}
        with patch.object(t, "save_ledger"), patch("trader.fno_trader.broadcast_option_exit_to_accounts"):
            ok = t.exit_position("SBIN29DEC261120PE", "Stop Loss", exit_price=17.20)
        self.assertTrue(ok)
        t.broker_adapter.cancel_order.assert_not_called()
        t.broker_adapter.place_order.assert_not_called()

    def test_has_opposite_equity_position_blocks_conflicting_fno(self):
        """F&O PE BUY is blocked when Cash Equity BUY is already open on the same stock."""
        import json, tempfile
        from trader import fno_trader
        with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as tf:
            json.dump({"open_positions": [{"symbol": "ICICIBANK", "side": "BUY", "qty": 100}]}, tf)
            tmp_path = tf.name
        conflict, reason = fno_trader.has_opposite_equity_position("ICICIBANK", "BUY", "PE", equity_ledger_path=tmp_path)
        self.assertTrue(conflict)
        self.assertIn("ICICIBANK", reason)

    def test_fno_focused_universe_15m_htf_and_equity_account_isolation(self):
        """Upgraded F&O filters: SBIN/RELIANCE focus, ADX>=25, 15m HTF bias, and Himanshu/Prateek isolated."""
        from unittest.mock import patch
        from trader import fno_trader

        self.assertEqual(fno_trader.FNO_ACTIVE_SCAN_SYMBOLS, {"SBIN", "RELIANCE"})
        self.assertEqual(fno_trader.FNO_MIRROR_ACCOUNTS, {"gautam"})
        self.assertGreaterEqual(fno_trader.FNO_MIN_ENTRY_ADX, 25.0)

        # Build 75 rising 5m bars -> 25 15m bars -> BULLISH HTF bias
        bull_5m = []
        for idx in range(75):
            day = 15 + (idx // 30)
            m_tot = 9 * 60 + 15 + ((idx % 30) * 5)
            hh, mm = m_tot // 60, m_tot % 60
            p = 1000.0 + idx * 2.0
            bull_5m.append([f"2026-12-{day:02d}T{hh:02d}:{mm:02d}:00+05:30", p - 0.5, p + 1.0, p - 1.0, p, 1000])
        self.assertEqual(fno_trader.compute_15m_htf_bias(bull_5m), "BULLISH")

        # Broadcast entry must only touch gautam, not himanshu or prateek
        mock_accounts = {
            "gautam": {"name": "Gautam", "ledger_file": "ledger.json", "capital": 1000000.0},
            "himanshu": {"name": "Himanshu", "ledger_file": "ledger_himanshu.json", "capital": 1000000.0},
            "prateek": {"name": "Prateek", "ledger_file": "ledger_prateek.json", "capital": 1000000.0},
            "fno": {"name": "F&O", "ledger_file": "ledger_fno.json", "capital": 200000.0},
        }
        pos_rec = {"symbol": "SBIN29DEC261090CE", "option_type": "CE", "entry_price": 18.0, "qty": 750, "entry_spot": 1088.0, "underlying": "SBIN", "sl_price": 15.3, "target_price": 23.4, "reason": "Test"}
        with patch("trader.fno_trader.get_all_active_accounts", return_value=mock_accounts), \
             patch("trader.fno_trader.locked_ledger_transaction") as mock_lock:
            fno_trader.broadcast_option_entry_to_accounts(pos_rec, 13500.0)
            mock_lock.assert_called_once()
            self.assertEqual(mock_lock.call_args[0][0].name, "ledger.json")

    def test_should_fetch_fno_symbol_skips_inactive_before_rest_call(self):
        """Inactive symbols without open positions must be skipped before getCandleData to prevent AB1021 rate limits."""
        from trader import fno_trader
        self.assertTrue(fno_trader.should_fetch_fno_symbol("SBIN", False, False, {"SBIN", "RELIANCE"}))
        self.assertTrue(fno_trader.should_fetch_fno_symbol("RELIANCE", False, False, {"SBIN", "RELIANCE"}))
        self.assertFalse(fno_trader.should_fetch_fno_symbol("BSE", False, False, {"SBIN", "RELIANCE"}))
        self.assertFalse(fno_trader.should_fetch_fno_symbol("TITAN", False, False, {"SBIN", "RELIANCE"}))
        self.assertTrue(fno_trader.should_fetch_fno_symbol("HDFCBANK", False, True, {"SBIN", "RELIANCE"}))


if __name__ == "__main__":
    unittest.main()

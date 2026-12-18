#!/usr/bin/env python3
"""
Regression tests for the December audit.

Each test pins one defect that was found in the live book, so that the specific
mistake cannot come back silently:

 1. CONFLUENCE counted correlated strategies as independent confirmations, and
    awarded a reward:risk bonus that was true by construction. Together those
    made the 65-point gate unreachable-to-fail, and the engine fired on ~24% of
    all bars.
 2. RiskEngine accepted trades whose target was smaller than the round-trip cost
    was large, which is how a break-even gross book became a large net loss.
 3. MultiAccountManager sized Himanshu's and Prateek's orders at a fixed 100
    shares, so risk per trade scaled with share price and max_loss_per_trade was
    never enforced for them.
 4. The F&O desk armed its breakeven lock at +12% against a +30% target, turning
    would-be winners into fee-sized losses, and would buy contracts expiring the
    same day.
 5. _atomic_write_file left its .tmp file behind whenever os.replace failed.
"""

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "trader"))
sys.path.insert(0, str(ROOT / "trader-alerts"))

from strategy_engine import StrategyEngine, STRATEGY_FAMILIES  # noqa: E402
from risk_engine import RiskEngine  # noqa: E402
import ledger_transaction  # noqa: E402


def setup(name, direction="LONG"):
    return {"strategy_name": name, "direction": direction,
            "reward_risk_ratio": 1.5}


class TestConfluenceIndependence(unittest.TestCase):
    def setUp(self):
        self.engine = StrategyEngine({"min_confluence_families": 2,
                                      "min_confluence_score": 65.0})

    def test_every_strategy_has_a_family(self):
        for name in self.engine.enabled_strategies:
            self.assertIn(name, STRATEGY_FAMILIES,
                          f"{name} has no family; it would count as independent")

    def test_two_trend_setups_are_one_confirmation(self):
        """The exact combination that used to auto-pass at 70 points."""
        score, _, families = self.engine._score_candidates(
            [setup("EMA_CHANNEL"), setup("TREND_MOMENTUM")], regime_aligned=False)
        self.assertEqual(len(families), 1)
        self.assertLess(score, 65.0,
                        "two same-family setups must not clear the gate")

    def test_four_trend_setups_are_still_one_confirmation(self):
        score, _, families = self.engine._score_candidates(
            [setup("EMA_CHANNEL"), setup("TREND_MOMENTUM"),
             setup("VWAP_PULLBACK"), setup("TREND_PULLBACK_RECLAIM")],
            regime_aligned=False)
        self.assertEqual(len(families), 1)
        self.assertLess(score, 65.0)

    def test_three_distinct_families_pass(self):
        score, _, families = self.engine._score_candidates(
            [setup("EMA_CHANNEL"), setup("ORB"),
             setup("RELATIVE_STRENGTH_BREAKOUT")], regime_aligned=False)
        self.assertEqual(len(families), 3)
        self.assertGreaterEqual(score, 65.0)

    def test_no_unconditional_reward_risk_bonus(self):
        """
        Targets are derived as risk * min_reward_risk, so a bonus gated on
        reward_risk_ratio >= min_reward_risk is always awarded. Score must not
        depend on that field at all.
        """
        a = setup("EMA_CHANNEL")
        b = dict(a)
        b["reward_risk_ratio"] = 0.1
        self.assertEqual(
            self.engine._score_candidates([a], False)[0],
            self.engine._score_candidates([b], False)[0],
        )


class TestDirectionSelection(unittest.TestCase):
    """
    evaluate() used `if long_candidates: ... elif short_candidates: ...`, so one
    weak long trigger returned NO_TRADE and a strong short setup on the same bar
    was never evaluated. Latent only because allow_short is false today.
    """

    BARS = {"close": [100.0] * 40, "high": [102.0] * 40, "low": [98.0] * 40,
            "open": [100.0] * 40, "volume": [1000] * 40}

    @staticmethod
    def _sig(name, direction):
        return {"symbol": "X", "exchange": "NSE", "direction": direction,
                "strategy_name": name, "entry_trigger": 100.0,
                "proposed_entry_price": 100.0, "stop_loss": 99.0,
                "target_price": 101.5, "reward_risk_ratio": 1.5}

    def _engine(self, allow_short):
        from unittest.mock import Mock
        e = StrategyEngine({
            "strategy_mode": "CONFLUENCE", "min_confluence_families": 2,
            "min_confluence_score": 65.0, "allow_short": allow_short,
            "enabled_strategies": ["VWAP_PULLBACK", "TREND_MOMENTUM", "ORB",
                                   "RELATIVE_STRENGTH_BREAKOUT"]})
        # one weak long (TREND only), three short setups spanning three families
        e.evaluate_vwap_pullback = Mock(return_value=self._sig("VWAP_PULLBACK", "LONG"))
        e.evaluate_trend_momentum = Mock(return_value=self._sig("TREND_MOMENTUM", "SHORT"))
        e.evaluate_orb = Mock(return_value=self._sig("ORB", "SHORT"))
        e.evaluate_relative_strength_breakout = Mock(
            return_value=self._sig("RELATIVE_STRENGTH_BREAKOUT", "SHORT"))
        return e

    def test_strong_short_is_not_suppressed_by_a_weak_long(self):
        sig = self._engine(allow_short=True).evaluate("X", self.BARS)
        self.assertEqual(sig["direction"], "SHORT")
        self.assertGreaterEqual(sig["confluence_score"], 65.0)

    def test_shorts_stay_disabled_when_configured_off(self):
        sig = self._engine(allow_short=False).evaluate("X", self.BARS)
        self.assertEqual(sig["direction"], "NO_TRADE")

    def test_two_qualifying_opposite_setups_produce_no_trade(self):
        from unittest.mock import Mock
        e = StrategyEngine({
            "strategy_mode": "CONFLUENCE", "min_confluence_families": 1,
            "min_confluence_score": 35.0, "allow_short": True,
            "enabled_strategies": ["VWAP_PULLBACK", "ORB"]})
        e.evaluate_vwap_pullback = Mock(return_value=self._sig("VWAP_PULLBACK", "LONG"))
        e.evaluate_orb = Mock(return_value=self._sig("ORB", "SHORT"))
        sig = e.evaluate("X", self.BARS)
        self.assertEqual(sig["direction"], "NO_TRADE")
        self.assertIn("Conflicting", sig["setup_description"])


class TestCostViabilityGate(unittest.TestCase):
    def setUp(self):
        self.cfg = {
            "budget": 1000000.0, "max_loss_per_trade_inr": 10000.0,
            "max_daily_loss_inr": 20000.0, "max_trades_per_day": 30,
            "max_orders_per_day": 60, "min_reward_risk": 1.5,
            "max_order_inr": 400000.0, "round_trip_cost_pct": 0.00111,
            "min_reward_cost_multiple": 6.0,
        }
        self.engine = RiskEngine(self.cfg)

    def _evaluate(self, entry, sl, tgt):
        return self.engine.evaluate_order_risk(
            symbol="SBIN", side="BUY", entry_price=entry, stop_loss=sl,
            target_price=tgt, available_cash=1000000.0, daily_realized_loss=0.0,
            current_trades_count=0, current_open_positions_count=0,
            today_orders_count=0, deployed_cash=0.0)

    def test_rejects_the_november_geometry(self):
        """0.20% stop / 0.30% target: the regime that lost Rs 66k in fees."""
        res = self._evaluate(1000.0, 998.0, 1003.0)
        self.assertFalse(res["passed"])
        self.assertTrue(any("round-trip cost" in r for r in res["reasons"]))

    def test_accepts_geometry_that_clears_cost(self):
        """0.70% stop / 1.05% target clears 0.111% round trip by ~9.5x."""
        res = self._evaluate(1000.0, 993.0, 1010.5)
        self.assertTrue(res["passed"], res["reasons"])
        self.assertGreater(res["quantity"], 0)

    @staticmethod
    def _geometry(px, sl_pct, rr=1.5):
        """Builds levels the way multi_live_trader does: risk first, then reward."""
        risk = round(px * sl_pct, 2)
        return round(px - risk, 2), round(px + risk * rr, 2)

    def test_gate_is_scale_invariant(self):
        """The gate is about percentages, so it must behave the same at any price."""
        for px in (50.0, 500.0, 5000.0):
            sl, tgt = self._geometry(px, 0.0020)
            tight = self._evaluate(px, sl, tgt)
            self.assertFalse(tight["passed"], f"tight geometry passed at {px}")

            sl, tgt = self._geometry(px, 0.0070)
            wide = self._evaluate(px, sl, tgt)
            self.assertTrue(wide["passed"],
                            f"wide geometry failed at {px}: {wide['reasons']}")


    def test_exactly_1_5R_geometry_survives_paise_rounding(self):
        """
        Levels reach the gate rounded to paise. On a low-priced stock that
        rounding can shave the reward below min_reward_risk even though the
        geometry was built as exactly 1.5R, which silently rejected valid
        signals (IDEA trades near Rs 10 and is in the F&O universe).
        """
        for px in (9.85, 25.0, 50.0, 161.86, 1087.0):
            sl, tgt = self._geometry(px, 0.0070)
            res = self._evaluate(px, sl, tgt)
            self.assertTrue(
                res["passed"],
                f"1.5R geometry rejected at price {px} "
                f"(sl={sl}, tgt={tgt}): {res['reasons']}")


class TestMultiAccountSizing(unittest.TestCase):
    """Risk per trade must not scale with share price."""

    def setUp(self):
        import account_manager
        self.mgr = account_manager.MultiAccountManager()

    def test_risk_per_trade_is_normalised_across_prices(self):
        acc = self.mgr.accounts.get("himanshu")
        self.assertIsNotNone(acc, "himanshu account missing from accounts.json")
        with open(ROOT / "trader" / "config.json", "r", encoding="utf-8") as cf:
            rr = float(json.load(cf).get("min_reward_risk", 1.5))
        risks = []
        for px in (161.86, 1087.0, 4272.0):
            sl = round(px * 0.992, 2)
            tgt = round(px + (px - sl) * rr, 2)
            qty, why = self.mgr._size_for_account(acc, "TEST", "BUY", px, sl, tgt)
            self.assertGreater(qty, 0, f"sized 0 at {px}: {why}")
            risks.append(qty * (px - sl))
        spread = max(risks) / min(risks)
        self.assertLess(spread, 1.10,
                        f"risk per trade varies {spread:.1f}x across prices: {risks}")

    def test_base_qty_is_ignored(self):
        import inspect
        sig = inspect.signature(self.mgr.execute_entry_for_all)
        self.assertIsNone(sig.parameters["base_qty"].default,
                          "base_qty must no longer default to a fixed lot")


class TestFnoGuards(unittest.TestCase):
    def test_breakeven_lock_sits_inside_the_target(self):
        import fno_trader
        self.assertGreater(fno_trader.BREAKEVEN_LOCK_PCT,
                           fno_trader.STOP_LOSS_PCT,
                           "breakeven lock must arm beyond the stop distance, "
                           "or noise closes winners at cost")
        self.assertLess(fno_trader.BREAKEVEN_LOCK_PCT, fno_trader.TARGET_PCT)

    def test_expiry_day_contracts_are_excluded(self):
        import fno_trader
        self.assertGreaterEqual(fno_trader.MIN_DAYS_TO_EXPIRY, 2)


class TestInstrumentClassification(unittest.TestCase):
    """
    'Is this a derivative?' was duplicated across risk_engine, ledger,
    multi_live_trader and the dashboard as `endswith(("CE","PE"))` plus a
    hardcoded allow-list of equity names. BAJFINANCE was on nobody's list.
    """

    def setUp(self):
        from instrument_kind import is_derivative_symbol, is_option_position
        self.is_deriv = is_derivative_symbol
        self.is_opt_pos = is_option_position

    def test_equity_tickers_ending_in_ce_or_pe_are_not_derivatives(self):
        for sym in ("BAJFINANCE", "RELIANCE", "RELIANCE_BSE", "GLAXO", "ONGC"):
            self.assertFalse(self.is_deriv(sym), f"{sym} misread as a derivative")

    def test_real_option_symbols_are_derivatives(self):
        for sym in ("SBIN29DEC261140CE", "BSE26DEC4050PE", "TITAN29DEC264750PE",
                    "BANKNIFTY26DEC52000CE", "NIFTY 25000 CE"):
            self.assertTrue(self.is_deriv(sym), f"{sym} misread as cash equity")

    def test_every_live_watchlist_symbol_classifies_as_equity(self):
        import multi_live_trader
        for w in multi_live_trader.build_watchlist():
            self.assertFalse(
                self.is_deriv(w["symbol"]),
                f"{w['symbol']} is in the equity watchlist but classifies as a "
                f"derivative, which routes it through the wrong cost model and "
                f"the wrong position-limit bucket")

    def test_explicit_option_type_field_wins(self):
        self.assertTrue(self.is_opt_pos({"symbol": "SBIN", "option_type": "CE"}))
        self.assertFalse(self.is_opt_pos({"symbol": "BAJFINANCE"}))

    def test_cost_gate_charges_option_cost_only_to_options(self):
        from risk_engine import RiskEngine
        r = RiskEngine({"allow_options": True})
        self.assertGreater(r.option_round_trip_cost_pct, r.round_trip_cost_pct)

        def verdict(sym):
            px = 1000.0
            risk = round(px * 0.0070, 2)
            return r.evaluate_order_risk(
                symbol=sym, side="BUY", entry_price=px,
                stop_loss=round(px - risk, 2), target_price=round(px + risk * 1.5, 2),
                available_cash=1000000.0, daily_realized_loss=0.0,
                current_trades_count=0, current_open_positions_count=0,
                today_orders_count=0, deployed_cash=0.0)

        self.assertTrue(verdict("BAJFINANCE")["passed"],
                        "BAJFINANCE must be charged the equity round trip")
        self.assertFalse(verdict("SBIN29DEC261140CE")["passed"],
                         "a 1.05% target cannot clear the option round trip")


class TestWatchlistSingleSource(unittest.TestCase):
    """
    'What to trade' was described in three disagreeing places. accounts.json is
    now the only one the trading path reads.
    """

    def test_watchlist_is_derived_from_accounts(self):
        import multi_live_trader
        with open(ROOT / "trader" / "accounts.json", "r", encoding="utf-8") as f:
            accounts = json.load(f)["accounts"]

        expected = set()
        for acc_id, info in accounts.items():
            if acc_id == "fno":
                continue
            if str(info.get("status", "ACTIVE")).upper() != "ACTIVE":
                continue
            for s in info.get("watchlist", []):
                if s.upper() in multi_live_trader.EQUITY_TOKENS:
                    expected.add(s.upper())

        actual = {w["symbol"] for w in multi_live_trader.build_watchlist()}
        self.assertEqual(actual, expected)

    def test_config_watchlist_key_is_not_consulted(self):
        """
        The dashboard writes config.json's `watchlist`. The trading path must not
        read it, or the two silently diverge again.
        """
        src = (ROOT / "trader" / "multi_live_trader.py").read_text(encoding="utf-8")
        self.assertNotIn('cfg.get("watchlist"', src)
        self.assertNotIn("cfg.get('watchlist'", src)

    def test_every_watchlist_entry_has_a_token(self):
        import multi_live_trader
        for w in multi_live_trader.build_watchlist():
            self.assertTrue(w.get("token"), f"{w['symbol']} has no exchange token")
            self.assertTrue(str(w["token"]).isdigit())


class TestPreflightGate(unittest.TestCase):
    """The live trader must refuse to run a build with no demonstrated edge."""

    def setUp(self):
        sys.path.insert(0, str(ROOT / "trader" / "validation"))
        import preflight
        self.preflight = preflight

    def test_negative_expectancy_fails(self):
        passed, reasons = self.preflight.evaluate({
            "n": 142, "expectancy": -476.43, "gross_expectancy": -230.27,
            "gross_pnl": -32698.0, "fee_share_of_gross": None,
            "winning_days": 16, "losing_days": 37,
        })
        self.assertFalse(passed)
        self.assertTrue(any("expectancy" in r for r in reasons))

    def test_no_gross_edge_is_called_out_as_a_signal_problem(self):
        _passed, reasons = self.preflight.evaluate({
            "n": 142, "expectancy": -476.43, "gross_expectancy": -230.27,
            "gross_pnl": -32698.0, "fee_share_of_gross": None,
            "winning_days": 16, "losing_days": 37,
        })
        self.assertTrue(
            any("entry signal" in r for r in reasons),
            "a negative gross edge must be reported as a signal problem, "
            "not left to look like a cost problem")

    def test_small_sample_fails_before_anything_else(self):
        passed, reasons = self.preflight.evaluate({
            "n": 12, "expectancy": 900.0, "gross_expectancy": 1000.0,
            "gross_pnl": 12000.0, "fee_share_of_gross": 0.1,
            "winning_days": 9, "losing_days": 1,
        })
        self.assertFalse(passed, "a tiny sample must not pass on a good number")
        self.assertEqual(len(reasons), 1)
        self.assertIn("sample too small", reasons[0])

    def test_genuinely_profitable_build_passes(self):
        passed, reasons = self.preflight.evaluate({
            "n": 150, "expectancy": 250.0, "gross_expectancy": 400.0,
            "gross_pnl": 60000.0, "fee_share_of_gross": 0.375,
            "winning_days": 32, "losing_days": 25,
        })
        self.assertTrue(passed, reasons)

    def test_live_trader_refuses_a_failing_verdict(self):
        import multi_live_trader
        cfg = {"require_preflight_pass": True}
        with tempfile.TemporaryDirectory() as td:
            val_dir = Path(td) / "trader" / "validation"
            val_dir.mkdir(parents=True, exist_ok=True)
            (val_dir / "preflight_result.json").write_text(
                json.dumps({"passed": False, "reasons": ["synthetic failing verdict"]}),
                encoding="utf-8",
            )
            orig_base = multi_live_trader.BASE_DIR
            multi_live_trader.BASE_DIR = Path(td)
            try:
                self.assertFalse(multi_live_trader.check_preflight(cfg))
            finally:
                multi_live_trader.BASE_DIR = orig_base

    def test_override_is_explicit(self):
        import multi_live_trader
        self.assertTrue(multi_live_trader.check_preflight(
            {"require_preflight_pass": False}))


class TestAtomicWriteCleanup(unittest.TestCase):
    def test_tmp_file_removed_when_replace_fails(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "ledger.json"
            target.write_text("{}", encoding="utf-8")
            real_replace = os.replace

            def boom(src, dst):
                raise PermissionError("target held open by another process")

            os.replace = boom
            try:
                with self.assertRaises(PermissionError):
                    ledger_transaction._atomic_write_file(
                        target, {"a": 1}, replace_attempts=1)
            finally:
                os.replace = real_replace
            leaked = list(Path(d).glob("*.tmp_*"))
            self.assertEqual(leaked, [], f"leaked temp files: {leaked}")

    def test_successful_write_leaves_no_tmp(self):
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "ledger.json"
            ledger_transaction._atomic_write_file(target, {"ok": True})
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")),
                             {"ok": True})
            self.assertEqual(list(Path(d).glob("*.tmp_*")), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

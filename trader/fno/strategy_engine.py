"""
Dual-Direction Options Strategy Engine (F&O Version 4.0).

Supports all 4 Core Strategies:
1. BUY CE (Bullish):
   - Strong uptrend (Supertrend Bullish, EMA 5>9>33, Spot > DayOpen, Spot > EMA9).
   - High momentum, breaking resistance or expanding volatility.
2. BUY PE (Bearish):
   - Strong downtrend (Supertrend Bearish, EMA 5<9<33, Spot < DayOpen, Spot < EMA9).
   - High downside momentum, breaking support.
3. SELL CE (Bearish / High IV Mean Reversion / Call Wall Rejection):
   - Market Bearish or Rangebound below DayOpen / Call Wall resistance.
   - IV Rank Elevated or Momentum Exhaustion -> Short OTM/ATM CE to harvest theta & delta decay.
4. SELL PE (Bullish / High IV Mean Reversion / Put Wall Bounce):
   - Market Bullish or Rangebound above DayOpen / Put Wall support.
   - IV Rank Elevated or Momentum Exhaustion -> Short OTM/ATM PE to harvest theta & delta decay.

Configuration Modes:
- 'BUY_ONLY': Traditional options buying only.
- 'BUY_AND_SELL': Intelligently selects between buying and selling based on regime, trend strength, and IV.
- 'SELL_ONLY': Exclusively sells options for premium decay.
"""

from typing import Dict, Any, Optional
from dataclasses import dataclass


@dataclass
class OptionSignal:
    should_trade: bool
    action: str              # 'BUY' or 'SELL'
    option_type: str         # 'CE' or 'PE'
    strategy_name: str       # 'BUY_CE', 'BUY_PE', 'SELL_CE', 'SELL_PE'
    market_bias: str         # 'BULLISH', 'BEARISH', 'NEUTRAL'
    confidence: float        # Confluence score 0.0 to 1.0
    reason: str
    suggested_strike_type: str  # 'ATM', 'OTM_1', 'ITM_1'
    risk_reward_ratio: float


class DualDirectionStrategyEngine:
    """
    Evaluates multi-timeframe confluence and market regime to generate
    high-probability directional option signals across all 4 strategy types.
    """

    @classmethod
    def evaluate_market_condition(
        cls,
        spot_price: float,
        day_open: float,
        st_dir: int,
        ema5: float,
        ema9: float,
        ema33: float,
        trading_mode: str = "BUY_AND_SELL",
        iv_rank: Optional[float] = None,
        call_wall: Optional[float] = None,
        put_wall: Optional[float] = None,
        oi_pcr: Optional[float] = None,
        vwap: Optional[float] = None,
        adx: Optional[float] = None,
        plus_di: Optional[float] = None,
        minus_di: Optional[float] = None,
        rsi: Optional[float] = None,
        prev_close: Optional[float] = None,
        benchmark_bias: Optional[str] = None
    ) -> OptionSignal:
        """
        Evaluates underlying price action, institutional VWAP, ADX trend strength,
        RSI momentum, OI structure, and broader NIFTY 50 bias to choose CALL vs PUT.
        """
        trading_mode = (trading_mode or "BUY_AND_SELL").upper()
        bench = (benchmark_bias or "NEUTRAL").upper()

        # Gap-aware anchor: a gap-up stock holding above prev_close & VWAP is NOT bearish
        above_anchor = (spot_price >= day_open) or (
            prev_close is not None and spot_price > prev_close * 1.003 and (vwap is None or spot_price >= vwap)
        )
        below_anchor = (spot_price < day_open) and (
            prev_close is None or spot_price <= prev_close * 0.997 or (vwap is not None and spot_price < vwap)
        )

        vwap_bull_ok = (vwap is None or vwap <= 0 or spot_price >= vwap)
        vwap_bear_ok = (vwap is None or vwap <= 0 or spot_price <= vwap)

        is_bull_trend = above_anchor and (spot_price >= ema33) and vwap_bull_ok
        is_bear_trend = below_anchor and (spot_price < ema33) and vwap_bear_ok
        is_strong_bull_momentum = (st_dir == 1) and (ema5 > ema9 > ema33) and (spot_price > ema9)
        is_strong_bear_momentum = (st_dir == -1) and (ema5 < ema9 < ema33) and (spot_price < ema9)

        # Trend strength & directional index (avoid buying options in low-ADX chop)
        adx_trend_ok = (adx is None or adx >= 20.0)
        di_bull_ok = (plus_di is None or minus_di is None or plus_di > minus_di)
        di_bear_ok = (plus_di is None or minus_di is None or minus_di > plus_di)
        rsi_bull_ok = (rsi is None or 50.0 <= rsi <= 82.0)
        rsi_bear_ok = (rsi is None or 18.0 <= rsi <= 50.0)
        pcr_bull_ok = (oi_pcr is None or oi_pcr >= 0.70)
        pcr_bear_ok = (oi_pcr is None or oi_pcr <= 1.35)

        # Broader Market Veto: Do not fight strong NIFTY 50 Bull/Bear trend unless extreme idiosyncratic crash/surge
        allow_bullish_entry = True
        allow_bearish_entry = True
        if bench == "BULLISH":
            extreme_stock_crash = (
                prev_close is not None and spot_price < prev_close * 0.99
                and spot_price < day_open and (adx is not None and adx >= 25.0)
            )
            if not extreme_stock_crash:
                allow_bearish_entry = False
        elif bench == "BEARISH":
            extreme_stock_surge = (
                prev_close is not None and spot_price > prev_close * 1.01
                and spot_price > day_open and (adx is not None and adx >= 25.0)
            )
            if not extreme_stock_surge:
                allow_bullish_entry = False

        # Volatility condition: IV Rank > 50 or Low-ADX chop favors option selling
        high_iv = (iv_rank is not None and iv_rank >= 50.0)

        # -------------------------------------------------------------
        # 1. BULLISH SCENARIOS
        # -------------------------------------------------------------
        if allow_bullish_entry and is_bull_trend and is_strong_bull_momentum:
            # Strong Momentum + ADX + DI + RSI + VWAP favors BUY CE
            if trading_mode in ("BUY_ONLY", "BUY_AND_SELL") and not high_iv and adx_trend_ok and di_bull_ok and rsi_bull_ok and pcr_bull_ok:
                return OptionSignal(
                    should_trade=True,
                    action="BUY",
                    option_type="CE",
                    strategy_name="BUY_CE",
                    market_bias="BULLISH",
                    confidence=0.88,
                    reason="Strong Bullish Confluence (Supertrend + EMA 5>9>33 + VWAP + ADX/DI + NIFTY Aligned)",
                    suggested_strike_type="ATM",
                    risk_reward_ratio=3.0
                )
            # If High IV, low ADX chop, or SELL_ONLY mode: SELL PE (Bullish theta decay)
            elif trading_mode in ("SELL_ONLY", "BUY_AND_SELL") and (high_iv or not adx_trend_ok or trading_mode == "SELL_ONLY"):
                return OptionSignal(
                    should_trade=True,
                    action="SELL",
                    option_type="PE",
                    strategy_name="SELL_PE",
                    market_bias="BULLISH",
                    confidence=0.80,
                    reason="Bullish Trend with High IV / Theta Harvest (Short PE at Support)",
                    suggested_strike_type="OTM_1" if put_wall else "ATM",
                    risk_reward_ratio=2.0
                )

        # Moderate Bullish Bounce / Put Wall Support holding (only within 1.5% of Put Wall)
        if allow_bullish_entry and is_bull_trend and put_wall and spot_price >= put_wall and ((spot_price - put_wall) / spot_price <= 0.015) and trading_mode in ("SELL_ONLY", "BUY_AND_SELL"):
            if st_dir == 1 and ema5 > ema9 and spot_price > ema9:
                return OptionSignal(
                    should_trade=True,
                    action="SELL",
                    option_type="PE",
                    strategy_name="SELL_PE",
                    market_bias="BULLISH",
                    confidence=0.75,
                    reason="Put Wall Support Defense (Short PE below Put Wall for Theta Decay)",
                    suggested_strike_type="OTM_1",
                    risk_reward_ratio=2.0
                )

        # -------------------------------------------------------------
        # 2. BEARISH SCENARIOS
        # -------------------------------------------------------------
        pe_adx_ok = (adx is None or adx >= 24.0)
        pe_dist_ok = (day_open <= 0 or ((day_open - spot_price) / day_open) >= 0.002)
        if allow_bearish_entry and is_bear_trend and is_strong_bear_momentum:
            # Strong Bearish Momentum + ADX>=24 + >=0.2% below DayOpen + DI + RSI + VWAP favors BUY PE
            if trading_mode in ("BUY_ONLY", "BUY_AND_SELL") and not high_iv and adx_trend_ok and pe_adx_ok and pe_dist_ok and di_bear_ok and rsi_bear_ok and pcr_bear_ok:
                return OptionSignal(
                    should_trade=True,
                    action="BUY",
                    option_type="PE",
                    strategy_name="BUY_PE",
                    market_bias="BEARISH",
                    confidence=0.88,
                    reason="Strong Bearish Confluence (Supertrend + EMA 5<9<33 + VWAP + ADX/DI + NIFTY Aligned)",
                    suggested_strike_type="ATM",
                    risk_reward_ratio=3.0
                )
            # If High IV, low ADX chop, or SELL_ONLY mode: SELL CE (Bearish theta decay)
            elif trading_mode in ("SELL_ONLY", "BUY_AND_SELL") and (high_iv or not adx_trend_ok or trading_mode == "SELL_ONLY"):
                return OptionSignal(
                    should_trade=True,
                    action="SELL",
                    option_type="CE",
                    strategy_name="SELL_CE",
                    market_bias="BEARISH",
                    confidence=0.80,
                    reason="Bearish Trend with High IV / Theta Harvest (Short CE at Resistance)",
                    suggested_strike_type="OTM_1" if call_wall else "ATM",
                    risk_reward_ratio=2.0
                )

        # Moderate Bearish Rejection / Call Wall Resistance holding (only within 1.5% of Call Wall)
        if allow_bearish_entry and is_bear_trend and call_wall and spot_price <= call_wall and ((call_wall - spot_price) / spot_price <= 0.015) and trading_mode in ("SELL_ONLY", "BUY_AND_SELL"):
            if st_dir == -1 and ema5 < ema9 and spot_price < ema9:
                return OptionSignal(
                    should_trade=True,
                    action="SELL",
                    option_type="CE",
                    strategy_name="SELL_CE",
                    market_bias="BEARISH",
                    confidence=0.75,
                    reason="Call Wall Resistance Rejection (Short CE above Call Wall for Theta Decay)",
                    suggested_strike_type="OTM_1",
                    risk_reward_ratio=2.0
                )

        # -------------------------------------------------------------
        # 3. NO TRADE / REGIME MISALIGNMENT
        # -------------------------------------------------------------
        no_trade_reason = "No clear directional confluence."
        if bench == "BULLISH" and is_strong_bear_momentum:
            no_trade_reason = "Bearish stock setup blocked: Broader NIFTY 50 is in Bull Run."
        elif bench == "BEARISH" and is_strong_bull_momentum:
            no_trade_reason = "Bullish stock setup blocked: Broader NIFTY 50 is Bearish."
        elif st_dir == -1 and is_bull_trend:
            no_trade_reason = "Supertrend bearish but Market is in Bull Regime (Spot >= DayOpen). Counter-trend trade blocked."
        elif st_dir == 1 and is_bear_trend:
            no_trade_reason = "Supertrend bullish but Market is in Bear Regime (Spot < DayOpen). Counter-trend trade blocked."
        elif adx is not None and adx < 20.0:
            no_trade_reason = f"Sideways market (ADX {adx:.1f} < 20): option buying skipped to avoid chop."

        return OptionSignal(
            should_trade=False,
            action="NONE",
            option_type="NONE",
            strategy_name="NO_TRADE",
            market_bias="NEUTRAL",
            confidence=0.0,
            reason=no_trade_reason,
            suggested_strike_type="NONE",
            risk_reward_ratio=0.0
        )

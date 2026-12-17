#!/usr/bin/env python3
"""
Single source of truth for "is this symbol a derivative?".

Several modules each had their own copy of the test, all of them variations on
`symbol.endswith(("CE", "PE"))` plus a hardcoded allow-list of equity tickers
that happen to end in those letters. BAJFINANCE was on nobody's allow-list, so
it was treated as an option by the risk engine, the ledger's position-limit
check and the dashboard. BAJFINANCE is in Prateek's watchlist.

A traded option symbol always carries an expiry and a strike, so it contains
digits (SBIN29DEC261140CE, BSE26DEC4050PE). A cash equity ticker does not, even
when it ends in CE or PE. That is the test used here, and it needs no
maintenance as the universe changes.
"""

import re

_OPTION_SUFFIX = re.compile(r"\d\s*(CE|PE)$")

# Substrings that only ever appear in a derivative, whether the caller passes a
# trading symbol or a human-readable label such as "NIFTY 50 (Index Futures)".
# No cash ticker in this universe contains them, and the bias is deliberately
# fail-safe: these are also consulted by the allow_options block check, where
# mistaking a derivative for equity is the dangerous direction.
_DERIVATIVE_WORDS = ("FUTURES", "FUT", "OPTIDX", "OPTSTK", "OPT")


def is_derivative_symbol(symbol) -> bool:
    """True for an option or futures contract, False for a cash equity ticker."""
    s = str(symbol or "").upper().strip()
    if not s:
        return False
    # Options: an expiry and strike mean digits are always present, which is what
    # separates SBIN29DEC261140CE from the equity ticker BAJFINANCE.
    if _OPTION_SUFFIX.search(s):
        return True
    if s.endswith(("CE", "PE")) and any(ch.isdigit() for ch in s):
        return True
    if any(w in s for w in _DERIVATIVE_WORDS):
        return True
    return False


def is_option_position(position) -> bool:
    """
    True when a ledger position record describes an option leg.

    An explicit `option_type` field is authoritative when present; otherwise the
    symbol is inspected.
    """
    if not isinstance(position, dict):
        return is_derivative_symbol(position)
    if position.get("option_type"):
        return True
    return is_derivative_symbol(position.get("symbol"))

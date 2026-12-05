"""Invalid provider bars (zero or inverted split-adjusted prices) in a volatile_swing snapshot fetch."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from trading_research.backtesting.alpaca_history import fetch_snapshot
from trading_research.backtesting.models import BacktestError
from trading_research.evidence_providers.models import PriceBar

DAYS = (date(2025, 11, 21), date(2025, 11, 24), date(2025, 11, 25), date(2025, 11, 26), date(2025, 11, 28))
AS_OF = datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


def _bar(symbol, day, close="10", *, low=None, high=None):
    c = Decimal(close)
    lo = Decimal(low) if low is not None else c - Decimal("0.5")
    hi = Decimal(high) if high is not None else c + Decimal("0.5")
    return PriceBar(symbol=symbol, session_date=day, open=c, high=hi, low=lo, close=c, volume=1000,
                    adjusted=True, provider="alpaca-data")


class _Client:
    def __init__(self, bars):
        self._bars = bars

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        return tuple(b for b in self._bars.get(symbol, []) if start <= b.session_date <= end)


def _fetch(client, symbols, exempt=()):
    return fetch_snapshot(client, symbols=symbols, start=DAYS[0], end=DAYS[-1], adjustment="split", as_of=AS_OF,
                          warmup_sessions=0, delisted=exempt)


def _good(symbol):
    return [_bar(symbol, d) for d in DAYS]


def test_an_exempt_symbol_starts_after_its_last_invalid_bar():
    # Heavy reverse splits adjust early prices to zero; history resumes once prices are valid.
    bars = [_bar("PENY", DAYS[0], "0", low="0", high="0"), _bar("PENY", DAYS[1], "0.0001", low="0", high="0.0001")]
    bars += [_bar("PENY", d) for d in DAYS[2:]]
    snapshot = _fetch(_Client({"PENY": bars, "SPY": _good("SPY")}), ("PENY", "SPY"), exempt=("PENY",))
    assert [b.session_date for b in snapshot.bars_by_symbol["PENY"]] == list(DAYS[2:])


def test_an_invalid_bar_mid_history_also_truncates_before_it():
    bars = _good("FLIP")
    bars[2] = _bar("FLIP", DAYS[2], "10", low="0", high="11")
    snapshot = _fetch(_Client({"FLIP": bars, "SPY": _good("SPY")}), ("FLIP", "SPY"), exempt=("FLIP",))
    assert [b.session_date for b in snapshot.bars_by_symbol["FLIP"]] == list(DAYS[3:])


def test_an_exempt_symbol_with_no_valid_bar_left_is_skipped():
    bars = [_bar("DEAD", d, "0", low="0", high="0") for d in DAYS]
    snapshot = _fetch(_Client({"DEAD": bars, "SPY": _good("SPY")}), ("DEAD", "SPY"), exempt=("DEAD",))
    assert snapshot.symbols == ("SPY",)


def test_a_non_exempt_symbol_with_an_invalid_bar_still_fails_and_names_it():
    bars = _good("SPY")
    bars[1] = _bar("SPY", DAYS[1], "0", low="0", high="0")
    with pytest.raises(BacktestError, match=r"SPY 2025-11-24: bar OHLC values are invalid"):
        _fetch(_Client({"SPY": bars}), ("SPY",))

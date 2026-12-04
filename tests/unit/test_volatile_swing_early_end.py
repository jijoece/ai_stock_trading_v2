"""Active listings that stop trading (stale SPACs, halted names) and SPAC exclusion for volatile_swing."""
from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import Decimal

import pytest

from trading_research.backtesting import volatile_swing_step7 as vs7
from trading_research.backtesting import volatile_universe as vu
from trading_research.backtesting.alpaca_history import fetch_snapshot
from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.volatile_universe import AssetMeta, asset_exclusions, load_asset_meta
from trading_research.evidence_providers.models import PriceBar

HEADER = "symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at"
STAMP = "2026-11-29T07:08:23Z"
DAY1, DAY2 = date(2025, 11, 26), date(2025, 11, 28)
AS_OF = datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


def _assets(tmp_path):
    path = tmp_path / "assets.csv"
    path.write_text("\n".join([
        HEADER,
        f"AAA,AAA Corp Common Stock,NYSE,active,us_equity,True,True,True,True,,{STAMP}",
        f"STALE,Stale Holdings Inc Common Stock,NASDAQ,active,us_equity,True,True,True,True,,{STAMP}",
        f"DELI,Delisted Corp,NASDAQ,inactive,us_equity,False,False,False,False,,{STAMP}",
        f"SPY,SPDR S&P 500 ETF Trust,ARCA,active,us_equity,True,True,True,True,,{STAMP}",
    ]) + "\n")
    return load_asset_meta(path)


class _Client:
    def __init__(self, bars):
        self._bars = bars

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        return tuple(b for b in self._bars.get(symbol, []) if start <= b.session_date <= end)


def _bar(symbol, day):
    c = Decimal("100")
    return PriceBar(symbol=symbol, session_date=day, open=c, high=c + 1, low=c - 1, close=c, volume=1000,
                    adjusted=True, provider="alpaca-data")


def test_every_candidate_may_end_early_but_the_benchmark_is_not_a_candidate(tmp_path):
    meta = _assets(tmp_path)
    assert vs7.early_end_exempt_symbols(meta) == ("AAA", "DELI", "STALE")
    assert "SPY" not in vs7.early_end_exempt_symbols(meta)


def test_an_active_listing_that_stopped_trading_no_longer_aborts_the_fetch(tmp_path):
    exempt = vs7.early_end_exempt_symbols(_assets(tmp_path))
    client = _Client({
        "AAA": [_bar("AAA", DAY1), _bar("AAA", DAY2)],
        "STALE": [_bar("STALE", DAY1)],  # listed active, last traded before the final session (like BOWN)
        "SPY": [_bar("SPY", DAY1), _bar("SPY", DAY2)],
    })
    kwargs = dict(symbols=("AAA", "STALE", "SPY"), start=DAY1, end=DAY2, adjustment="split", as_of=AS_OF,
                  warmup_sessions=0)
    with pytest.raises(BacktestError, match="STALE"):
        fetch_snapshot(client, delisted=vs7.delisted_symbols(_assets(tmp_path)), **kwargs)
    snapshot = fetch_snapshot(client, delisted=exempt, **kwargs)
    assert snapshot.bars_by_symbol["STALE"][-1].session_date == DAY1


def test_the_benchmark_must_still_reach_the_last_session(tmp_path):
    exempt = vs7.early_end_exempt_symbols(_assets(tmp_path))
    client = _Client({"AAA": [_bar("AAA", DAY1), _bar("AAA", DAY2)], "SPY": [_bar("SPY", DAY1)]})
    with pytest.raises(BacktestError, match="SPY"):
        fetch_snapshot(client, symbols=("AAA", "SPY"), start=DAY1, end=DAY2, adjustment="split", as_of=AS_OF,
                       warmup_sessions=0, delisted=exempt)


@pytest.mark.parametrize("name", [
    "Bowen Acquisition Corp Ordinary Shares",
    "Ares Acquisition Corporation III",
    "American Drive Acquisition Company Class A Ordinary Shares",
    "Abony Acquisition Corp. I Class A Ordinary Shares",
    "Some Blank Check Company",
])
def test_spac_names_are_excluded(name):
    meta = AssetMeta("BOWN", name, "NASDAQ", "active")
    assert asset_exclusions(meta) == (vu.REASON_NON_COMMON_NAME,)


@pytest.mark.parametrize("name", ["Acquisition Holdings Software Inc", "Mergers Software Corp", "Core Acquire Inc"])
def test_non_spac_names_mentioning_acquisition_are_kept(name):
    assert asset_exclusions(AssetMeta("ACQ", name, "NASDAQ", "active")) == ()


class _StopAtSnapshot(Exception):
    pass


def test_the_report_uses_the_same_early_end_exemption_as_the_fetch_and_sweep(tmp_path, monkeypatch):
    from trading_research.backtesting import volatile_swing_report as report

    _assets(tmp_path)  # writes tmp_path / "assets.csv"
    seen = {}

    def capture(**kwargs):
        seen["delisted"] = tuple(sorted(kwargs["delisted"]))
        raise _StopAtSnapshot

    monkeypatch.setattr(report, "acquire_snapshot", capture)
    with pytest.raises(_StopAtSnapshot):
        report.run_volatile_swing_report(
            strategy_config_path=None, symbols=("AAA", "STALE", "DELI"),
            in_sample=(date(2024, 1, 2), date(2024, 6, 28)), out_of_sample=(date(2024, 7, 1), date(2024, 12, 31)),
            initial_cash=Decimal("100000"), data_source="snapshot", snapshot_path=tmp_path / "unused.json",
            asset_meta_path=tmp_path / "assets.csv", earnings_csv_path=tmp_path / "unused.csv",
        )
    expected = tuple(s for s in vs7.early_end_exempt_symbols(_assets(tmp_path)) if s in {"AAA", "STALE", "DELI"})
    assert seen["delisted"] == expected == ("AAA", "DELI", "STALE")

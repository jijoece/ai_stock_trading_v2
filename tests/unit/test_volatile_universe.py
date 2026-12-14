"""Point-in-time volatility universe screen (docs/volatile-swing-plan.md section 4.1).

Offline and fixture-based: the real data/alpaca-assets.csv is never read.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import random
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from tests.unit._backtest_history_helpers import session_dates
from trading_research.backtesting import volatile_universe as vu
from trading_research.backtesting.models import BacktestError, HistoricalBar
from trading_research.backtesting.volatile_universe import (
    AssetMeta,
    asset_exclusions,
    inactive_common_stock_candidates,
    load_asset_meta,
    screen_session,
    screen_universe,
    summarize_inactive_coverage,
)
from trading_research.evaluation.market_calendar import regular_session_close

START = date(2023, 1, 3)
HISTORY = 230
DAYS = session_dates(START, HISTORY + 10)
LAST = DAYS[HISTORY - 1]  # session under test


def bars(symbol: str, *, pad: str = "0.02", close: str = "50", volume: int = 1_000_000,
         count: int = HISTORY, days: list[date] | None = None) -> tuple[HistoricalBar, ...]:
    """Flat close with a fixed high/low pad, so ATR(14) is exactly 2*pad*close."""
    c, p = Decimal(close), Decimal(pad)
    return tuple(
        HistoricalBar(
            symbol=symbol, session_date=day, open=c, high=c * (1 + p), low=c * (1 - p), close=c,
            volume=volume, available_at=regular_session_close(day), source_id="test",
        )
        for day in (days or DAYS)[:count]
    )


def meta(symbol: str, name: str | None = None, *, exchange: str = "NASDAQ", status: str = "active",
         asset_class: str = "us_equity") -> AssetMeta:
    return AssetMeta(
        symbol=symbol, name=name or f"{symbol} Corp Common Stock", exchange=exchange, status=status,
        asset_class=asset_class,
    )


def universe(pads: dict[str, str]) -> tuple[dict[str, tuple[HistoricalBar, ...]], dict[str, AssetMeta]]:
    return {s: bars(s, pad=p) for s, p in pads.items()}, {s: meta(s) for s in pads}


PADS = {"AAA": "0.010", "BBB": "0.020", "CCC": "0.030", "DDD": "0.040", "EEE": "0.050"}


# -- ranking and cutoff -------------------------------------------------------------------


def test_top_fraction_keeps_most_volatile_and_ranks_everyone_passing():
    data, assets = universe(PADS)
    result = screen_session(LAST, data, assets)
    assert result.session == LAST
    assert result.eligible == ("EEE",)  # ceil(0.2 * 5) = 1
    assert result.ranks == {"EEE": 1, "DDD": 2, "CCC": 3, "BBB": 4, "AAA": 5}
    assert result.exclusions == {s: (vu.REASON_NOT_TOP,) for s in ("AAA", "BBB", "CCC", "DDD")}


@pytest.mark.parametrize(("n", "expected"), [(1, 1), (2, 1), (5, 1), (6, 2), (10, 2), (11, 3)])
def test_cutoff_is_ceil_of_fraction_and_at_least_one(n, expected):
    pads = {f"S{chr(65 + i)}": str(Decimal("0.005") * (i + 1)) for i in range(n)}
    data, assets = universe(pads)
    result = screen_session(LAST, data, assets)
    assert len(result.eligible) == expected
    assert result.eligible == tuple(sorted(pads, reverse=True))[:expected]


def test_no_candidates_gives_empty_result():
    result = screen_session(LAST, {}, {})
    assert result.eligible == () and dict(result.ranks) == {} and dict(result.exclusions) == {}


def test_ties_break_by_symbol_and_input_order_is_irrelevant():
    pads = {s: "0.020" for s in ("ZZZ", "AAA", "MMM", "CCC", "BBB")}
    data, assets = universe(pads)
    baseline = screen_session(LAST, data, assets, top_fraction=Decimal("0.6"))
    assert baseline.eligible == ("AAA", "BBB", "CCC")
    rng = random.Random(7)
    for _ in range(5):
        keys = list(data)
        rng.shuffle(keys)
        shuffled_data = {k: tuple(reversed(data[k])) if rng.random() < 0.5 else data[k] for k in keys}
        shuffled_assets = {k: assets[k] for k in reversed(keys)}
        again = screen_session(LAST, shuffled_data, shuffled_assets, top_fraction=Decimal("0.6"))
        assert again == baseline


# -- point in time -------------------------------------------------------------------------


def test_future_bars_do_not_change_the_result():
    data, assets = universe(PADS)
    baseline = screen_session(LAST, data, assets)
    extended = {s: bars(s, pad=p, count=HISTORY + 10) for s, p in PADS.items()}
    # Make every later bar wild: a different winner, tiny price, zero-ish liquidity.
    wild = {}
    for s, series in extended.items():
        later = bars(s, pad="0.30" if s == "AAA" else "0.001", close="1", volume=1, count=HISTORY + 10)[HISTORY:]
        wild[s] = series[:HISTORY] + later
    assert screen_session(LAST, wild, assets) == baseline
    assert screen_session(LAST, extended, assets) == baseline


def test_mutating_bars_after_the_session_changes_nothing():
    data, assets = universe(PADS)
    baseline = screen_session(LAST, data, assets)
    mutated = {
        s: series[:HISTORY - 1] + (replace(series[-1], close=series[-1].close),)  # session bar untouched
        for s, series in data.items()
    }
    assert screen_session(DAYS[HISTORY - 2], mutated, assets) == screen_session(DAYS[HISTORY - 2], data, assets)
    assert screen_session(LAST, mutated, assets) == baseline


def test_a_later_session_is_screened_on_its_own_history():
    longer = {s: bars(s, pad=p, count=HISTORY + 5) for s, p in PADS.items()}
    assets = {s: meta(s) for s in PADS}
    assert screen_session(DAYS[HISTORY + 4], longer, assets).session == DAYS[HISTORY + 4]


def test_delisted_symbol_is_eligible_through_its_last_bar_then_no_bar():
    last_bar_index = HISTORY - 3
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    data["GONE"] = bars("GONE", pad="0.060", count=last_bar_index + 1)
    assets["GONE"] = meta("GONE", status="inactive")
    on_last_bar = screen_session(DAYS[last_bar_index], data, assets)
    assert on_last_bar.eligible == ("GONE",)
    after = screen_session(DAYS[last_bar_index + 1], data, assets)
    assert "GONE" not in after.eligible and "GONE" not in after.ranks
    assert after.exclusions["GONE"] == (vu.REASON_NO_BAR,)
    assert screen_session(LAST, data, assets).exclusions["GONE"] == (vu.REASON_NO_BAR,)


def test_symbol_with_no_bar_on_a_given_session_is_no_bar_even_with_later_bars():
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    skipped = DAYS[HISTORY - 5]
    data["BBB"] = tuple(b for b in data["BBB"] if b.session_date != skipped)
    result = screen_session(skipped, data, assets)
    assert result.exclusions["BBB"] == (vu.REASON_NO_BAR,)


# -- exclusion reasons ---------------------------------------------------------------------


def test_thin_history_is_excluded_with_reason():
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    for exact, expected_ok in ((220, True), (219, False)):
        data["THIN"] = bars("THIN", pad="0.090", days=DAYS[HISTORY - exact:], count=exact)
        assets["THIN"] = meta("THIN")
        result = screen_session(LAST, data, assets)
        assert (("THIN" in result.ranks) is expected_ok), exact
        if not expected_ok:
            assert result.exclusions["THIN"] == (vu.REASON_HISTORY,)
            assert result.eligible == ("BBB",)


def test_history_threshold_is_a_parameter():
    data, assets = universe({"AAA": "0.010"})
    data["NEW"] = bars("NEW", pad="0.030", days=DAYS[HISTORY - 60:], count=60)
    assets["NEW"] = meta("NEW")
    assert screen_session(LAST, data, assets).exclusions["NEW"] == (vu.REASON_HISTORY,)
    assert "NEW" in screen_session(LAST, data, assets, min_history=60).ranks


def test_price_and_dollar_volume_floors():
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    data["CHEAP"] = bars("CHEAP", pad="0.05", close="9.99", volume=10_000_000)  # $99.9M, price < 10
    data["THNLY"] = bars("THNLY", pad="0.05", close="50", volume=499_999)  # $24.99M
    data["EDGE"] = bars("EDGE", pad="0.05", close="10", volume=2_500_000)  # exactly $25M, price == 10
    for s in ("CHEAP", "THNLY", "EDGE"):
        assets[s] = meta(s)
    result = screen_session(LAST, data, assets)
    assert result.exclusions["CHEAP"] == (vu.REASON_PRICE,)
    assert result.exclusions["THNLY"] == (vu.REASON_DOLLAR_VOLUME,)
    assert "EDGE" in result.ranks and "EDGE" in result.eligible


def test_dollar_volume_uses_only_the_latest_twenty_sessions():
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    recent_thin = bars("RCNT", pad="0.05", volume=100_000_000)[: HISTORY - 20] + bars(
        "RCNT", pad="0.05", volume=1)[HISTORY - 20:]
    data["RCNT"] = recent_thin
    assets["RCNT"] = meta("RCNT")
    assert screen_session(LAST, data, assets).exclusions["RCNT"] == (vu.REASON_DOLLAR_VOLUME,)


# -- price basis: a split after the session never changes its screen --------------------------


def _split_case(symbol: str, *, raw_close: str, raw_volume: int, factor: str):
    """Raw bars as traded, and the same bars split-adjusted for a split *after* LAST: prices divided by
    `factor`, volumes multiplied by it (factor 10 = a later 10:1 split; 0.1 = a later 1:10 reverse split)."""
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    raw = dict(data, **{symbol: bars(symbol, pad="0.05", close=raw_close, volume=raw_volume)})
    f = Decimal(factor)
    adjusted = dict(data, **{symbol: bars(
        symbol, pad="0.05", close=str(Decimal(raw_close) / f), volume=int(raw_volume * f),
    )})
    assets[symbol] = meta(symbol)
    return raw, adjusted, assets


def test_a_later_reverse_split_cannot_admit_a_stock_that_traded_below_the_price_floor():
    raw, adjusted, assets = _split_case("RVRS", raw_close="2", raw_volume=20_000_000, factor="0.1")
    assert "RVRS" in screen_session(LAST, adjusted, assets).ranks  # the look-ahead: adjusted close reads $20
    result = screen_session(LAST, adjusted, assets, price_bars_by_symbol=raw)
    assert result.exclusions["RVRS"] == (vu.REASON_PRICE,)


def test_a_later_forward_split_cannot_exclude_a_stock_that_traded_above_the_price_floor():
    raw, adjusted, assets = _split_case("FWRD", raw_close="50", raw_volume=1_000_000, factor="10")
    assert screen_session(LAST, adjusted, assets).exclusions["FWRD"] == (vu.REASON_PRICE,)  # adjusted: $5
    assert "FWRD" in screen_session(LAST, adjusted, assets, price_bars_by_symbol=raw).ranks


@pytest.mark.parametrize("factor", ["10", "0.1", "3"])
def test_screen_with_unadjusted_price_bars_is_invariant_to_a_later_split(factor):
    raw, adjusted, assets = _split_case("SPLT", raw_close="12", raw_volume=3_000_000, factor=factor)
    sessions = DAYS[HISTORY - 5:HISTORY]
    assert screen_universe(sessions, adjusted, assets, price_bars_by_symbol=raw) == screen_universe(
        sessions, raw, assets, price_bars_by_symbol=raw,
    )


def test_a_missing_unadjusted_bar_excludes_fail_closed():
    raw, adjusted, assets = _split_case("GAP", raw_close="50", raw_volume=1_000_000, factor="1")
    raw = dict(raw, GAP=raw["GAP"][:-1])  # no unadjusted bar for LAST
    assert screen_session(LAST, adjusted, assets, price_bars_by_symbol=raw).exclusions["GAP"] == (vu.REASON_NO_BAR,)
    del raw["GAP"]
    assert screen_session(LAST, adjusted, assets, price_bars_by_symbol=raw).exclusions["GAP"] == (vu.REASON_NO_BAR,)


# -- raw-close price floor (v2 plan V7): raw_closes moves the price rule only ---------------------


def _raw_closes(data):
    return {s: {b.session_date: b.close for b in series} for s, series in data.items()}


def test_raw_close_floor_admits_a_split_stock_adjusted_below_ten_dollars():
    raw, adjusted, assets = _split_case("FWRD", raw_close="50", raw_volume=1_000_000, factor="10")  # adjusted $5
    assert screen_session(LAST, adjusted, assets).exclusions["FWRD"] == (vu.REASON_PRICE,)
    assert "FWRD" in screen_session(LAST, adjusted, assets, raw_closes=_raw_closes(raw)).ranks


def test_raw_close_floor_excludes_a_split_stock_adjusted_above_ten_dollars():
    raw, adjusted, assets = _split_case("RVRS", raw_close="2", raw_volume=20_000_000, factor="0.1")  # adjusted $20
    assert "RVRS" in screen_session(LAST, adjusted, assets).ranks
    result = screen_session(LAST, adjusted, assets, raw_closes=_raw_closes(raw))
    assert result.exclusions["RVRS"] == (vu.REASON_PRICE,)


def test_raw_close_floor_leaves_dollar_volume_and_volatility_on_the_screened_bars():
    raw, adjusted, assets = _split_case("SPLT", raw_close="50", raw_volume=1_000_000, factor="10")
    baseline = screen_session(LAST, adjusted, assets, min_price=Decimal("1"))
    closes = _raw_closes(raw)
    closes["SPLT"] = {day: Decimal("999") for day in closes["SPLT"]}  # any value above the floor
    assert screen_session(LAST, adjusted, assets, min_price=Decimal("1"), raw_closes=closes) == baseline
    assert screen_session(LAST, adjusted, assets, raw_closes=None) == screen_session(LAST, adjusted, assets)


def test_a_missing_raw_close_for_the_session_is_no_bar():
    raw, adjusted, assets = _split_case("GAP", raw_close="50", raw_volume=1_000_000, factor="1")
    closes = _raw_closes(raw)
    del closes["GAP"][LAST]
    sessions = DAYS[HISTORY - 2:HISTORY]
    results = screen_universe(sessions, adjusted, assets, raw_closes=closes)
    assert results[LAST].exclusions["GAP"] == (vu.REASON_NO_BAR,)
    assert "GAP" in results[DAYS[HISTORY - 2]].ranks
    del closes["GAP"]
    assert screen_session(LAST, adjusted, assets, raw_closes=closes).exclusions["GAP"] == (vu.REASON_NO_BAR,)


def test_multiple_failures_list_every_reason_in_stable_order():
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    data["BAD"] = bars("BAD", pad="0.05", close="5", volume=10, days=DAYS[HISTORY - 30:], count=30)
    assets["BAD"] = meta("BAD", "Bad Growth ETF")
    result = screen_session(LAST, data, assets)
    assert result.exclusions["BAD"] == (vu.REASON_NON_COMMON_NAME, vu.REASON_PRICE, vu.REASON_HISTORY)


def test_unknown_symbol_is_excluded_fail_closed():
    data, assets = universe({"AAA": "0.010", "BBB": "0.020"})
    data["MYST"] = bars("MYST", pad="0.090")
    result = screen_session(LAST, data, assets)
    assert result.exclusions["MYST"] == (vu.REASON_UNKNOWN_ASSET,)
    assert "MYST" not in result.ranks
    assert result.eligible == ("BBB",)


def test_all_reason_codes_are_stable_strings():
    assert {
        vu.REASON_UNKNOWN_ASSET: "unknown_asset", vu.REASON_AMBIGUOUS_ASSET: "ambiguous_asset_rows",
        vu.REASON_NOT_US_EQUITY: "not_us_equity_class", vu.REASON_EXCHANGE: "unsupported_exchange",
        vu.REASON_STATUS: "unsupported_status", vu.REASON_NON_COMMON_NAME: "non_common_stock_name",
        vu.REASON_NO_BAR: "no_bar", vu.REASON_PRICE: "price_below_minimum",
        vu.REASON_DOLLAR_VOLUME: "dollar_volume_below_minimum", vu.REASON_HISTORY: "insufficient_history",
        vu.REASON_NOT_TOP: "not_top_volatility", vu.REASON_NON_TICKER_SYMBOL: "non_ticker_symbol",
    } == {k: k for k in (
        "non_ticker_symbol", "unknown_asset", "ambiguous_asset_rows", "not_us_equity_class", "unsupported_exchange",
        "unsupported_status", "non_common_stock_name", "no_bar", "price_below_minimum",
        "dollar_volume_below_minimum", "insufficient_history", "not_top_volatility")}


def test_invalid_parameters_are_rejected():
    with pytest.raises(BacktestError):
        screen_session(LAST, {}, {}, top_fraction=Decimal("0"))
    with pytest.raises(BacktestError):
        screen_session(LAST, {}, {}, top_fraction=Decimal("1.5"))
    with pytest.raises(BacktestError):
        screen_session(LAST, {}, {}, min_history=0)
    with pytest.raises(BacktestError):
        screen_session(LAST, {}, {}, min_price=Decimal("0"))
    with pytest.raises(BacktestError):
        screen_session(LAST, {}, {}, min_dollar_volume=Decimal("-1"))


def test_duplicate_bar_dates_are_rejected():
    series = bars("AAA")
    with pytest.raises(BacktestError):
        screen_session(LAST, {"AAA": series + (series[-1],)}, {"AAA": meta("AAA")})


# -- screen_universe -----------------------------------------------------------------------


def test_screen_universe_matches_screen_session_per_date():
    longer = {s: bars(s, pad=p, count=HISTORY + 4) for s, p in PADS.items()}
    assets = {s: meta(s) for s in PADS}
    sessions = DAYS[HISTORY - 2:HISTORY + 2]
    result = screen_universe(reversed(sessions), longer, assets)
    assert list(result) == sorted(sessions)
    for day in sessions:
        assert result[day] == screen_session(day, longer, assets)


# -- asset classification ------------------------------------------------------------------


@pytest.mark.parametrize("name", [
    "Direxion Daily Energy Bear 2X ETF", "iShares Treasury Floating Rate Bond ETF",
    "DB Gold Short ETN due February 15, 2038", "Teucrium Sugar Fund", "SPDR Gold Trust",
    "ProShares UltraPro QQQ", "Some 3x Leveraged Biotech", "Inverse Volatility Product",
    "TUYA Inc. American Depositary Shares", "Foo SPONSORED ADR (Germany)", "Foo Holdings ADS",
    "Acme Corp Warrants", "Acme Rights (expiration 03/01/23)", "B&R Technology Merger Corp. Units",
    "Affiliated Managers Group 4.750% Junior Subordinated Notes due 2060", "Acme Corp Preferred Stock",
    "CONTRA ABIOMED INC",
])
def test_non_common_names_are_excluded(name):
    assert asset_exclusions(meta("X", name)) == (vu.REASON_NON_COMMON_NAME,)


@pytest.mark.parametrize("name", [
    "Apple Inc. Common Stock", "Tesla, Inc. Common Stock", "OIO Group Ordinary Shares",
    "Ultragenyx Pharmaceutical Inc. Common Stock", "Trustmark Corporation Common Stock",
    "Class A Common Stock of Example Holdings",
])
def test_common_stock_names_pass(name):
    assert asset_exclusions(meta("X", name)) == ()


def test_exchange_status_and_class_rules():
    assert asset_exclusions(meta("X", exchange="OTC")) == (vu.REASON_EXCHANGE,)
    assert asset_exclusions(meta("X", exchange="ARCA")) == (vu.REASON_EXCHANGE,)
    assert asset_exclusions(meta("X", exchange="NYSE")) == ()
    assert asset_exclusions(meta("X", exchange="AMEX", status="inactive")) == ()
    assert asset_exclusions(meta("X", status="halted")) == (vu.REASON_STATUS,)
    assert asset_exclusions(meta("X", asset_class="crypto")) == (vu.REASON_NOT_US_EQUITY,)
    assert asset_exclusions(None) == (vu.REASON_UNKNOWN_ASSET,)


@pytest.mark.parametrize("symbol", ["004ESC018", "016CVR029", "09175M887", "292505104", "ABCDEF", "BRK.BCD", "AB-C", "a"])
def test_non_ticker_symbols_are_excluded(symbol):
    # Alpaca's inactive export holds CUSIP-style escrow/CVR placeholders that the bars API rejects.
    assert asset_exclusions(meta(symbol, status="inactive")) == (vu.REASON_NON_TICKER_SYMBOL,)


@pytest.mark.parametrize("symbol", ["A", "AAPL", "GOOGL", "BRK.B", "BF.A"])
def test_ordinary_tickers_pass_the_symbol_rule(symbol):
    assert asset_exclusions(meta(symbol)) == ()


ASSET_HEADER = "symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at"


def write_assets(tmp_path: Path, rows: list[str]) -> Path:
    path = tmp_path / "assets.csv"
    path.write_text("\n".join([ASSET_HEADER, *rows]) + "\n", encoding="utf-8")
    return path


def test_load_asset_meta_from_fixture_export(tmp_path):
    stamp = "2026-11-29T07:08:23Z"
    path = write_assets(tmp_path, [
        f'aaa,"Alpha, Inc. Common Stock",NASDAQ,active,us_equity,True,True,True,True,has_options;overnight_tradable,{stamp}',
        f"DEAD,Dead Corp Common Stock,NYSE,inactive,us_equity,False,False,False,False,,{stamp}",
        f"SPYX,Big Index ETF,ARCA,active,us_equity,True,True,True,True,,{stamp}",
        f"OTCX,Otc Corp Common Stock,OTC,active,us_equity,True,False,False,False,,{stamp}",
        # reused symbol: a delisted stock and a newer ETF disagree -> ambiguous, fail closed
        f"REUS,Old Reuse Corp Common Stock,NYSE,inactive,us_equity,False,False,False,False,,{stamp}",
        f"REUS,Reuse Growth ETF,NASDAQ,active,us_equity,True,True,True,True,,{stamp}",
        # reused symbol where both rows are fine -> eligible
        f"SAME,Same Corp Common Stock,NYSE,inactive,us_equity,False,False,False,False,,{stamp}",
        f"SAME,Same Corp Common Stock,NYSE,active,us_equity,True,True,True,True,,{stamp}",
    ])
    loaded = load_asset_meta(path)
    assert list(loaded) == sorted(loaded)
    assert loaded["AAA"] == AssetMeta("AAA", "Alpha, Inc. Common Stock", "NASDAQ", "active", "us_equity", stamp)
    assert asset_exclusions(loaded["AAA"]) == ()
    assert asset_exclusions(loaded["DEAD"]) == ()
    assert asset_exclusions(loaded["SPYX"]) == (vu.REASON_EXCHANGE, vu.REASON_NON_COMMON_NAME)
    assert asset_exclusions(loaded["OTCX"]) == (vu.REASON_EXCHANGE,)
    assert asset_exclusions(loaded["REUS"]) == (vu.REASON_AMBIGUOUS_ASSET,)
    assert asset_exclusions(loaded["SAME"]) == ()
    assert inactive_common_stock_candidates(loaded) == ("DEAD",)  # SAME has an active row


def test_load_asset_meta_rejects_missing_columns_and_files(tmp_path):
    bad = tmp_path / "bad.csv"
    bad.write_text("symbol,name\nAAA,Alpha\n", encoding="utf-8")
    with pytest.raises(BacktestError, match="lacks columns"):
        load_asset_meta(bad)
    with pytest.raises(BacktestError, match="cannot read"):
        load_asset_meta(tmp_path / "missing.csv")


# -- inactive-asset coverage probe (offline parts) -----------------------------------------


def test_summarize_inactive_coverage_counts_window_overlap():
    coverage = {
        "A": {"bars": 100, "first": "2019-01-02", "last": "2021-05-03"},
        "B": {"bars": 0, "first": None, "last": None, "error": "ProviderError"},
        "C": {"bars": 10, "first": "2015-01-02", "last": "2017-12-29"},  # ends before window
    }
    summary = summarize_inactive_coverage(
        ["A", "B", "C", "D"], coverage, start=date(2018, 1, 1), end=date(2026, 11, 28))
    assert summary == {
        "window": ["2018-01-01", "2026-11-28"], "candidates": 4, "probed": 3, "not_probed": 1,
        "with_bars_in_window": 1, "without_bars_in_window": 2, "coverage_fraction": "0.3333",
    }
    empty = summarize_inactive_coverage([], {}, start=date(2018, 1, 1), end=date(2026, 1, 1))
    assert empty["coverage_fraction"] is None


SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "probe_inactive_asset_coverage.py"


def load_script():
    spec = importlib.util.spec_from_file_location("probe_inactive_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class FakeClient:
    def __init__(self, history: dict[str, list[date]]):
        self.history, self.calls = history, []

    def get_price_history(self, symbol, *, start=None, end=None, as_of=None, adjustment="raw"):
        self.calls.append(symbol)
        if symbol == "BOOM":
            raise RuntimeError("secret-looking provider text")
        return tuple(type("Bar", (), {"session_date": d})() for d in self.history.get(symbol, []))


def test_probe_script_round_trip_with_fake_client(tmp_path, capsys):
    probe = load_script()
    stamp = "2026-11-29T07:08:23Z"
    assets = write_assets(tmp_path, [
        f"DEAD,Dead Corp Common Stock,NYSE,inactive,us_equity,False,False,False,False,,{stamp}",
        f"GONE,Gone Corp Common Stock,NASDAQ,inactive,us_equity,False,False,False,False,,{stamp}",
        f"BOOM,Boom Corp Common Stock,NASDAQ,inactive,us_equity,False,False,False,False,,{stamp}",
        f"LIVE,Live Corp Common Stock,NASDAQ,active,us_equity,True,True,True,True,,{stamp}",
        f"ETFX,Some ETF,ARCA,inactive,us_equity,False,False,False,False,,{stamp}",
    ])
    cands, cov = tmp_path / "cands.txt", tmp_path / "cov.json"
    assert probe.main(["candidates", "--assets-csv", str(assets), "--out", str(cands)]) == 0
    assert cands.read_text().split() == ["BOOM", "DEAD", "GONE"]
    assert probe.main(["candidates", "--assets-csv", str(assets), "--out", str(cands)]) == 2  # no overwrite
    client = FakeClient({"DEAD": [date(2019, 1, 2), date(2020, 3, 2)]})
    assert probe.main(["fetch", "--candidates", str(cands), "--out", str(cov), "--end", "2026-11-28"], client=client) == 0
    assert client.calls == ["BOOM", "DEAD", "GONE"]
    stored = json.loads(cov.read_text())
    assert stored["BOOM"] == {"bars": 0, "first": None, "last": None, "error": "RuntimeError"}
    assert "secret" not in cov.read_text()
    assert stored["DEAD"]["bars"] == 2 and stored["GONE"]["bars"] == 0
    capsys.readouterr()
    assert probe.main(["summarize", "--candidates", str(cands), "--coverage", str(cov), "--end", "2026-11-28"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["with_bars_in_window"] == 1 and summary["without_bars_in_window"] == 2


def test_probe_sample_is_deterministic_and_spread():
    probe = load_script()
    symbols = [f"S{i:03d}" for i in range(100)]
    assert probe.sample_candidates(symbols, None) == tuple(symbols)
    sample = probe.sample_candidates(reversed(symbols), 10)
    assert sample == probe.sample_candidates(symbols, 10)
    assert len(sample) == 10 and sample[0] == "S000" and sample[-1] == "S090"
    with pytest.raises(BacktestError):
        probe.sample_candidates(symbols, 0)


# -- safety boundary -----------------------------------------------------------------------


def test_universe_module_imports_no_broker_model_or_scheduler_code():
    tree = ast.parse(Path(vu.__file__).read_text(encoding="utf-8"))
    imported: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
    forbidden = ("broker", "alpaca", "anthropic", "openai", "llm", "scheduler", "paper", "requests", "httpx")
    assert not [name for name in imported if any(word in name.lower() for word in forbidden)], imported

"""volatile_swing daily candidates, stage 3 (docs/volatile-swing-plan.md Step 6A.2).

Offline: handcrafted bars written to temp snapshot files; the one "alpaca" path uses a fake client in
place of the real one. No network, credential, broker or model call.
"""
from __future__ import annotations

import ast
import json
import pathlib
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trading_research.analysis.screener import load_screening_config
from trading_research.backtesting import strategy_backtest_runner as runner
from trading_research.backtesting.alpaca_history import (
    SNAPSHOT_PROVIDER,
    AlpacaHistoricalDataProvider,
    fetch_snapshot,
    read_snapshot,
    write_snapshot,
)
from trading_research.backtesting.fixture_history import FIXTURE_PROVIDER
from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.screening_profile import profile_hash
from trading_research.backtesting.volatile_swing_report import price_basis_snapshot_path, run_configuration
from trading_research.backtesting.volatile_universe import load_asset_meta, screen_universe
from trading_research.evaluation.market_calendar import is_trading_day
from trading_research.evidence_providers.models import PriceBar
from trading_research.forward_testing.volatile_swing_candidates import run_volatile_swing_candidates
from trading_research.forward_testing.volatile_swing_paper_cycle import run_volatile_swing_paper_cycle
from trading_research.paper_books.strategy_bridge import OUTCOME_INTENT_CREATED_PENDING_FILL
from trading_research.storage import paper_books_repositories as pb_repo
from trading_research.storage.database import connect
from trading_research.storage.strategy_signals_repositories import (
    StrategySignalConflictError,
    list_strategy_signals,
)
from trading_research.strategies.config import DEFAULT_STRATEGY_CONFIG_PATH, load_volatile_swing_config
from trading_research.strategies.contracts import (
    derive_strategy_evaluation_id,
    derive_strategy_signal_content_id,
)
from trading_research.strategies.earnings_dates import load_earnings_dates
from trading_research.strategies.volatile_swing import position_size

SRC = pathlib.Path(__file__).resolve().parents[2] / "src" / "trading_research"
AS_OF = date(2024, 6, 28)
NOW = datetime(2024, 7, 1, tzinfo=timezone.utc)
QUIET = tuple(f"Q{letter}" for letter in "ABCDEFG")
# AAA: setup A on AS_OF. BBB: setup B on AS_OF. QUIET: low volatility. NEW: short history.
STOCKS = ("AAA", "BBB", *QUIET, "NEW")
STAGE_3 = "STAGE_3_DAILY_READ_ONLY_CANDIDATE_LIST"
STAGE_2 = "STAGE_2_HISTORICAL_BACKTEST"


# ---- handcrafted history --------------------------------------------------------------------------

def _sessions(start: date, end: date) -> list[date]:
    days, day = [], start
    while day <= end:
        if is_trading_day(day):
            days.append(day)
        day += timedelta(days=1)
    return days


def _sessions_back(day: date, anchor: date) -> int:
    """Trading sessions from `day` up to `anchor` (0 on the anchor; negative after it)."""
    if day <= anchor:
        return len(_sessions(day, anchor)) - 1
    return -(len(_sessions(anchor, day)) - 1)


class Client:
    """Same call shape as the Alpaca market-data client; prices are a pure function of the date."""

    def __init__(self, provider: str = FIXTURE_PROVIDER) -> None:
        self.provider = provider
        self.requested: list[str] = []
        self.starts: set[date] = set()

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        self.requested.append(symbol)
        self.starts.add(start)
        if symbol == "DELI":
            return ()
        first = max(start, date(2024, 4, 1)) if symbol == "NEW" else start
        days = _sessions(first, end)
        if not days:
            return ()
        offset = _sessions_back(days[0], AS_OF)
        bars = []
        for index, day in enumerate(days):
            back = offset - index
            open_, high, low, close = self._prices(symbol, back, day.toordinal() % 2)
            bars.append(PriceBar(
                symbol=symbol, session_date=day, open=open_, high=high, low=low, close=close,
                volume=3_000_000, adjusted=adjustment != "raw", provider=self.provider,
            ))
        return tuple(bars)

    @staticmethod
    def _prices(symbol: str, back: int, parity: int):
        d = Decimal
        if symbol == "SPY":
            return d("400"), d("401"), d("399"), d("400")
        even = back % 2 == 0
        if symbol == "AAA":  # wide bars; two sharp down closes into AS_OF
            close = {0: d("18.0"), 1: d("19.0")}.get(back, d("20.1") if even else d("19.9"))
            return close, close + d("0.9"), close - d("0.9"), close
        if symbol in ("BBB", "NEW"):  # steady 19.2..20.8 range; AS_OF closes near the bottom, ticking up
            close = {0: d("19.45"), 1: d("19.35"), 2: d("19.5")}.get(back, d("20.5") if even else d("19.6"))
            return close, d("20.8"), d("19.2"), close
        close = d("20.05") if even else d("19.95")
        return close, close + d("0.1"), close - d("0.1"), close


class ReverseSplitClient(Client):
    """AAA reverse-splits 1:10 after AS_OF: it traded near $2 (on ten times the shares) through AS_OF, so only
    the split-adjusted history, fetched after the split, shows it near $20. Dollar volume is the same either way."""

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        bars = super().get_price_history(symbol, start=start, end=end, as_of=as_of, adjustment=adjustment)
        if symbol != "AAA" or adjustment != "raw":
            return bars
        tenth = Decimal("10")
        return tuple(PriceBar(
            symbol=bar.symbol, session_date=bar.session_date, open=bar.open / tenth, high=bar.high / tenth,
            low=bar.low / tenth, close=bar.close / tenth, volume=bar.volume * 10, adjusted=False,
            provider=bar.provider,
        ) for bar in bars)


def _write_snapshot(
    path: pathlib.Path, *, start: date = AS_OF - timedelta(days=125), end: date = AS_OF, client: Client | None = None,
):
    """Write the split-adjusted snapshot and its unadjusted companion (`<name>.raw.json`), as a fetch does."""
    snapshots = {}
    price_path = price_basis_snapshot_path(path)
    assert price_path is not None
    for adjustment, target in (("split", path), ("raw", price_path)):
        snapshots[adjustment] = fetch_snapshot(
            client or Client(), symbols=(*STOCKS, "DELI", "SPY"), start=start, end=end, adjustment=adjustment,
            as_of=datetime(end.year, end.month, end.day, 23, 59, 59, tzinfo=timezone.utc),
            provider=FIXTURE_PROVIDER, delisted=(*STOCKS, "DELI"),
        )
        write_snapshot(target, snapshots[adjustment])
    return snapshots["split"]


def _assets(tmp_path):
    header = "symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at"
    stamp = "2024-06-01T00:00:00+00:00"
    path = tmp_path / "assets.csv"
    path.write_text("\n".join([
        header,
        *(f"{s},{s} Corp,NYSE,active,us_equity,True,True,True,True,,{stamp}" for s in STOCKS),
        f"DELI,Delisted Corp,NYSE,inactive,us_equity,False,False,False,False,,{stamp}",
        f"ETFX,Example ETF,NYSE,active,us_equity,True,True,True,True,,{stamp}",
    ]) + "\n")
    return path


def _earnings(tmp_path, *, name="earnings.csv", reports=("2024-05-10", "2024-08-09"), symbols=STOCKS):
    path = tmp_path / name
    path.write_text("\n".join([
        "symbol,report_date,source,captured_at",
        *(f"{s},{day},fixture,2024-06-01T00:00:00+00:00" for s in symbols for day in reports),
    ]) + "\n")
    return path


def _config(tmp_path, *, stage=STAGE_3, mode="shadow", name="strategies.yaml", old=None, new=None):
    text = DEFAULT_STRATEGY_CONFIG_PATH.read_text()
    entry = "  volatile_swing:\n    mode: backtest"
    assert entry in text and f"activation_stage: {STAGE_2}" in text
    text = text.replace(f"activation_stage: {STAGE_2}", f"activation_stage: {stage}", 1)
    text = text.replace(entry, f"  volatile_swing:\n    mode: {mode}")
    if old is not None:
        assert old in text
        text = text.replace(old, new, 1)
    path = tmp_path / name
    path.write_text(text)
    return path


@pytest.fixture()
def world(tmp_path):
    snapshot = tmp_path / "snapshot.json"
    _write_snapshot(snapshot)
    conn = connect(tmp_path / "db.sqlite3")
    return {
        "tmp": tmp_path, "conn": conn,
        "kwargs": dict(
            as_of=AS_OF, snapshot_path=snapshot, assets_csv=_assets(tmp_path), earnings_csv=_earnings(tmp_path),
            conn=conn, data_source="fixture", strategy_config_path=_config(tmp_path), env={}, now=NOW,
        ),
    }


def _run(world, **overrides):
    return run_volatile_swing_candidates(**{**world["kwargs"], **overrides})


def _rows(world):
    return list_strategy_signals(world["conn"], strategy_id="volatile_swing")


# ---- gates ------------------------------------------------------------------------------------

@pytest.mark.parametrize("stage, mode, match", [
    (STAGE_2, "backtest", "STAGE_3"),
    (STAGE_2, "shadow", "STAGE_3"),
    (STAGE_3, "backtest", "shadow or paper"),
])
def test_refuses_below_stage_3_or_outside_shadow_and_paper(world, stage, mode, match):
    config = _config(world["tmp"], stage=stage, mode=mode, name="gate.yaml")
    with pytest.raises(BacktestError, match=match):
        _run(world, strategy_config_path=config)
    assert _rows(world) == []


def test_the_committed_configuration_is_refused(world):
    with pytest.raises(BacktestError, match="STAGE_3"):
        _run(world, strategy_config_path=None)


def test_a_strategy_stage_below_3_is_refused_even_when_the_global_stage_allows_it(world):
    config = _config(world["tmp"], stage=STAGE_3, mode=f"shadow\n    activation_stage: {STAGE_2}", name="own.yaml")
    with pytest.raises(BacktestError, match="STAGE_3"):
        _run(world, strategy_config_path=config)


def test_paper_mode_is_accepted(world):
    config = _config(world["tmp"], stage="STAGE_5_LOCAL_PAPER_BOOK", mode="paper", name="paper.yaml")
    report = _run(world, strategy_config_path=config)
    assert report["mode"] == "paper" and report["eligible_signals"]


def test_a_disabled_strategy_is_refused(world):
    config = _config(world["tmp"], name="off.yaml", old="  enabled: true\n  setup_a_rsi2_entry",
                     new="  enabled: false\n  setup_a_rsi2_entry")
    with pytest.raises(BacktestError, match="disabled"):
        _run(world, strategy_config_path=config)


@pytest.mark.parametrize("overrides, match", [
    (dict(now=datetime(2024, 6, 28, 15, 0, tzinfo=timezone.utc)), "has not closed"),
    (dict(as_of=date(2024, 6, 29)), "not a trading session"),
    (dict(data_source="csv"), "unknown data source"),
])
def test_refuses_an_unclosed_or_non_trading_session_before_reading_data(world, overrides, match):
    missing = world["tmp"] / "never.json"
    with pytest.raises(BacktestError, match=match):
        _run(world, snapshot_path=missing, **overrides)
    assert not missing.exists() and _rows(world) == []


# ---- report and persistence ---------------------------------------------------------------------

def test_report_and_persisted_evaluations(world):
    report = _run(world)
    assert report["as_of"] == "2024-06-28" and report["strategy_id"] == "volatile_swing"
    universe = report["universe"]
    assert universe["symbols"] == ["AAA", "BBB"] or universe["symbols"] == ["BBB", "AAA"]
    assert universe["size"] == 2
    assert universe["exclusion_counts"] == {"insufficient_history": 1, "not_top_volatility": len(QUIET)}
    assert universe["candidate_symbols"] == len(STOCKS) + 1  # DELI is a candidate, the ETF is not
    assert universe["symbols_without_history"] == 1
    assert report["evaluations"] == 2 == report["recorded"] and report["already_recorded"] == 0

    ranked = report["eligible_signals"]
    assert [(s["rank"], s["symbol"], s["setup"]) for s in ranked] == [(1, "AAA", "A"), (2, "BBB", "B")]
    assert ranked[0]["signal_exit"] == "close_above_sma_5" and ranked[0]["exit_level"] is None
    assert ranked[1]["signal_exit"] == "range_midpoint" and ranked[1]["exit_level"] == 20.0
    assert Decimal(ranked[0]["initial_stop_reference"]) < Decimal(ranked[0]["limit_reference"])

    text = " ".join(report["caveats"])
    assert "not financial advice" in text and "A1" in text and "Unvalidated" in text
    assert "max_share_price" in text and "max_realized_volatility" in text

    rows = {r["symbol"]: r for r in _rows(world)}
    assert set(rows) == {"AAA", "BBB"}
    snapshot = read_snapshot(world["kwargs"]["snapshot_path"])
    for symbol, row in rows.items():
        assert row["status"] == "ELIGIBLE" and row["session_date"] == "2024-06-28"
        assert row["data_provider"] == FIXTURE_PROVIDER and row["snapshot_hash"] == snapshot.content_hash
        assert row["screening_profile_hash"] == profile_hash(load_screening_config(None))
        assert row["production_screening_status"] == "NOT_EVALUATED" and len(row["record_hash"]) == 64
    assert report["data"]["snapshot_hash"] == snapshot.content_hash
    assert {s["signal_content_id"] for s in ranked} == {r["signal_content_id"] for r in rows.values()}
    json.dumps(report)  # the report is plain JSON


def _upcoming(tmp_path, *, name="upcoming.csv", day="2024-08-09", captured="2024-06-27T22:00:00+00:00",
              symbols=STOCKS):
    path = tmp_path / name
    path.write_text("\n".join([
        "symbol,report_date,source,captured_at",
        *(f"{s},{day},calendar,{captured}" for s in symbols),
    ]) + "\n")
    return path


def test_filed_history_alone_cannot_cover_the_current_session(world):
    # The documented SEC CSV holds only filed reports: nothing after the June 28 holding window.
    filed_only = _earnings(world["tmp"], name="filed.csv", reports=("2024-02-09", "2024-05-10"))
    report = _run(world, earnings_csv=filed_only)
    assert report["eligible_signals"] == []
    assert report["reason_code_counts"]["earnings_not_covered"] == 2
    assert report["earnings"]["upcoming_calendar"] is False
    assert any("upcoming-earnings calendar" in caveat for caveat in report["caveats"])


def test_an_upcoming_calendar_supplies_the_report_after_the_window(world):
    filed_only = _earnings(world["tmp"], name="filed.csv", reports=("2024-02-09", "2024-05-10"))
    report = _run(world, earnings_csv=filed_only, upcoming_earnings_csv=_upcoming(world["tmp"]))
    assert [s["symbol"] for s in report["eligible_signals"]] == ["AAA", "BBB"]
    assert report["earnings"] == {
        "symbols_covered": len(STOCKS), "upcoming_calendar": True, "symbols_with_upcoming_dates": len(STOCKS),
    }
    assert not any("upcoming-earnings calendar" in caveat for caveat in report["caveats"])


def test_a_scheduled_report_inside_the_holding_window_blocks_the_entry(world):
    filed_only = _earnings(world["tmp"], name="filed.csv", reports=("2024-02-09", "2024-05-10"))
    report = _run(world, earnings_csv=filed_only, upcoming_earnings_csv=_upcoming(world["tmp"], day="2024-07-02"))
    assert report["eligible_signals"] == []
    assert report["reason_code_counts"]["earnings_in_holding_window"] == 2


@pytest.mark.parametrize("captured, match", [
    ("2024-07-02T00:00:00+00:00", "after the decision"),   # captured after NOW (July 1)
    ("2024-06-01T00:00:00+00:00", "refresh it"),           # 27 days before the session
])
def test_a_future_or_stale_calendar_is_refused(world, captured, match):
    with pytest.raises(BacktestError, match=match):
        _run(world, upcoming_earnings_csv=_upcoming(world["tmp"], captured=captured))
    assert _rows(world) == []


def test_calendar_rows_on_or_before_the_session_are_ignored(world):
    filed_only = _earnings(world["tmp"], name="filed.csv", reports=("2024-02-09", "2024-05-10"))
    report = _run(world, earnings_csv=filed_only, upcoming_earnings_csv=_upcoming(world["tmp"], day="2024-06-28"))
    assert report["earnings"]["symbols_with_upcoming_dates"] == 0
    assert report["eligible_signals"] == []


def test_non_eligible_evaluations_are_persisted_too(world):
    earnings = _earnings(world["tmp"], name="blocked.csv", reports=("2024-05-10", "2024-07-02", "2024-08-09"))
    report = _run(world, earnings_csv=earnings)
    assert report["eligible_signals"] == [] and report["status_counts"] == {"NOT_ELIGIBLE": 2}
    assert report["reason_code_counts"]["earnings_in_holding_window"] == 2
    assert [r["status"] for r in _rows(world)] == ["NOT_ELIGIBLE", "NOT_ELIGIBLE"]


def test_rerun_is_a_noop(world):
    first = _run(world)
    before = [tuple(r) for r in _rows(world)]
    again = _run(world, now=NOW + timedelta(days=3))
    assert again["recorded"] == 0 and again["already_recorded"] == 2
    assert again["eligible_signals"] == first["eligible_signals"]
    assert [tuple(r) for r in _rows(world)] == before


def test_a_later_recorded_quarter_does_not_disturb_a_rerun(world):
    _run(world)
    appended = _earnings(world["tmp"], name="appended.csv", reports=("2024-05-10", "2024-08-09", "2024-11-08"))
    assert _run(world, earnings_csv=appended)["recorded"] == 0


@pytest.mark.parametrize("reports, symbols", [
    (("2024-05-10", "2024-08-16"), STOCKS),                  # revised date, same signals
    (("2024-05-10", "2024-07-02", "2024-08-09"), STOCKS),    # now blocked: signals change
    (("2024-05-10", "2024-08-09"), ("AAA",)),                # BBB loses coverage
])
def test_a_rerun_with_different_inputs_conflicts_and_writes_nothing(world, reports, symbols):
    _run(world)
    before = [tuple(r) for r in _rows(world)]
    changed = _earnings(world["tmp"], name="changed.csv", reports=reports, symbols=symbols)
    with pytest.raises(StrategySignalConflictError):
        _run(world, earnings_csv=changed)
    assert [tuple(r) for r in _rows(world)] == before


def test_a_rerun_with_a_changed_universe_conflicts(world):
    _run(world)
    before = [tuple(r) for r in _rows(world)]
    assets = world["kwargs"]["assets_csv"]
    narrowed = world["tmp"] / "narrowed.csv"
    narrowed.write_text("\n".join(l for l in assets.read_text().splitlines() if not l.startswith("BBB,")) + "\n")
    with pytest.raises(StrategySignalConflictError):
        _run(world, assets_csv=narrowed)
    assert [tuple(r) for r in _rows(world)] == before


# ---- fetching -----------------------------------------------------------------------------------

def test_the_alpaca_snapshot_is_fetched_once_with_the_sip_feed_and_enough_history(world, monkeypatch):
    client, feeds = Client(provider=SNAPSHOT_PROVIDER), []

    def factory(env=None, *, feed="iex"):
        feeds.append(feed)
        return client

    monkeypatch.setattr(runner, "alpaca_client_from_environment", factory)
    path = world["tmp"] / "fetched" / "2024-06-28.json"
    report = _run(world, data_source="alpaca", snapshot_path=path)
    assert feeds == ["sip", "sip"]  # the split-adjusted snapshot, then its unadjusted companion
    assert sorted(client.requested) == sorted((*STOCKS, "DELI", "SPY") * 2)
    snapshot = read_snapshot(path)
    assert snapshot.end == AS_OF and snapshot.adjustment == "split" and "DELI" not in snapshot.symbols
    assert len(snapshot.bars_by_symbol["SPY"]) >= 280
    price_snapshot = read_snapshot(path.with_name("2024-06-28.raw.json"))
    assert price_snapshot.end == AS_OF and price_snapshot.adjustment == "raw"
    assert set(price_snapshot.symbols) == set(snapshot.symbols)
    assert report["data"]["provider"] == SNAPSHOT_PROVIDER and len(report["eligible_signals"]) == 2
    assert report["data"]["screen_price_snapshot_hash"] == price_snapshot.content_hash
    assert report["data"]["screen_price_adjustment"] == "raw"

    monkeypatch.setattr(runner, "alpaca_client_from_environment", _forbidden_client)
    again = _run(world, data_source="alpaca", snapshot_path=path)
    assert again["recorded"] == 0 and again["data"]["snapshot_hash"] == snapshot.content_hash
    assert again["data"]["screen_price_snapshot_hash"] == price_snapshot.content_hash


def test_a_split_after_the_session_cannot_change_its_eligibility(world, monkeypatch):
    """AAA traded near $2 through AS_OF and reverse-splits 1:10 later. A fetch after the split shows it near
    $20 in split-adjusted history; the screen's $10 rule reads the unadjusted companion, so AAA stays out."""
    client = ReverseSplitClient(provider=SNAPSHOT_PROVIDER)
    monkeypatch.setattr(runner, "alpaca_client_from_environment", lambda env=None, *, feed="iex": client)
    path = world["tmp"] / "split" / "2024-06-28.json"
    report = _run(world, data_source="alpaca", snapshot_path=path)

    adjusted = read_snapshot(path)
    assert adjusted.bars_by_symbol["AAA"][-1].close == Decimal("18.0")  # what the split-adjusted rule would read
    assert "AAA" not in report["universe"]["symbols"]
    assert report["universe"]["exclusion_counts"].get("price_below_minimum") == 1
    assert [entry["symbol"] for entry in report["eligible_signals"]] == ["BBB"]
    assert {row["symbol"] for row in _rows(world)} == set(report["universe"]["symbols"])

    # Control: the same split-adjusted bars alone would have let AAA in.
    provider = AlpacaHistoricalDataProvider(adjusted)
    end_of_data = datetime(2024, 6, 28, 23, 59, 59, tzinfo=timezone.utc)
    stock_bars = {
        s: provider.bars(symbol=s, start=adjusted.fetch_start, end=AS_OF, as_of=end_of_data)
        for s in adjusted.symbols if s != "SPY"
    }
    adjusted_only = screen_universe([AS_OF], stock_bars, load_asset_meta(world["kwargs"]["assets_csv"]))
    assert "AAA" in adjusted_only[AS_OF].eligible


def _forbidden_client(*_args, **_kwargs):
    raise AssertionError("a rerun must be offline")


def test_alpaca_data_needs_a_snapshot_path(world):
    with pytest.raises(BacktestError, match="snapshot"):
        _run(world, data_source="alpaca", snapshot_path=None)


def test_a_benchmark_missing_the_session_fails_closed(world):
    short = world["tmp"] / "short.json"
    _write_snapshot(short, end=date(2024, 6, 27))
    with pytest.raises(BacktestError):
        _run(world, snapshot_path=short)
    assert _rows(world) == []


# ---- parity with the backtest path ----------------------------------------------------------------

def test_candidate_signals_equal_the_backtest_signals_for_each_session(world):
    start, end = date(2024, 5, 1), date(2024, 7, 31)
    long_path = world["tmp"] / "long.json"
    _write_snapshot(long_path, start=date(2023, 10, 2), end=end)
    snapshot = read_snapshot(long_path)
    provider = AlpacaHistoricalDataProvider(snapshot)
    end_of_data = datetime(2024, 7, 31, 23, 59, 59, tzinfo=timezone.utc)
    bars = {
        s: provider.bars(symbol=s, start=snapshot.fetch_start, end=end, as_of=end_of_data) for s in snapshot.symbols
    }
    earnings, covered = load_earnings_dates(world["kwargs"]["earnings_csv"])
    universe = screen_universe(
        _sessions(start, end), {s: b for s, b in bars.items() if s != "SPY"},
        load_asset_meta(world["kwargs"]["assets_csv"]),
    )
    config = load_volatile_swing_config(world["kwargs"]["strategy_config_path"])
    _, backtest_signals, _ = run_configuration(
        config, "parity", start, end, universe=universe, earnings=earnings, covered=covered, provider=provider,
        bars=bars, benchmark="SPY", screening_config=load_screening_config(None),
        snapshot_hash=snapshot.content_hash, initial_cash=Decimal("25000"),
    )
    sessions = [AS_OF, *(d for d in _sessions(date(2024, 6, 18), date(2024, 7, 5)) if d != AS_OF)]
    compared = 0
    for day in sessions:
        expected = [s for s in backtest_signals if s.data_as_of.date() == day]
        report = _run(
            world, as_of=day, snapshot_path=long_path, now=datetime(2024, 8, 1, tzinfo=timezone.utc),
        )
        got = report["eligible_signals"]
        assert [s["symbol"] for s in got] == [s.symbol for s in expected], day  # same signals, same rank order
        assert [s["signal_content_id"] for s in got] == [derive_strategy_signal_content_id(s) for s in expected]
        assert [s["strategy_evaluation_id"] for s in got] == [derive_strategy_evaluation_id(s) for s in expected]
        compared += len(expected)
    at_anchor = [s.symbol for s in backtest_signals if s.data_as_of.date() == AS_OF]
    assert at_anchor == ["AAA", "BBB"] and compared >= 2


def test_a_longer_snapshot_gives_the_same_records_as_the_session_snapshot(world):
    """The evaluation reads a fixed lookback ending at the session, so later or older bars change nothing."""
    _run(world)
    longer = world["tmp"] / "longer.json"
    _write_snapshot(longer, start=date(2023, 10, 2), end=date(2024, 7, 31))
    again = _run(world, snapshot_path=longer, now=datetime(2024, 8, 1, tzinfo=timezone.utc))
    assert again["recorded"] == 0 and again["already_recorded"] == 2


# ---- boundary and CLI -----------------------------------------------------------------------------

def test_the_candidate_path_imports_no_broker_runtime_or_model_module():
    # Data-only modules (models, errors, config) are shared with the generic candidate path and may load; what
    # must never load is a model SDK or provider, the broker/runtime packages or any paper-order module.
    code = (
        "import sys, trading_research.forward_testing.volatile_swing_candidates\n"
        "banned = ('anthropic', 'openai', 'claude_agent_sdk', 'trading_paper_runtime', 'lumibot', 'alpaca',\n"
        "          'trading_research.shadow', 'trading_research.research.orchestration',\n"
        "          'trading_research.paper_books.external_broker', 'trading_research.paper_books.strategy_bridge',\n"
        "          'trading_research.paper_books.recurring_scheduler', 'trading_research.paper_books.lifecycle',\n"
        "          'trading_research.forward_testing.paper_cycle')\n"
        "found = sorted(m for m in sys.modules if any(m == b or m.startswith(b + '.') for b in banned)\n"
        "               or 'codex' in m or m.startswith('trading_research.research.') and 'provider' in m)\n"
        "print(found)\n"
    )
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert done.stdout.strip() == "[]"
    tree = ast.parse((SRC / "forward_testing" / "volatile_swing_candidates.py").read_text())
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.ImportFrom):
            names = [(node.module or "")] if node.level == 0 else [(node.module or "").split(".")[0]]
        elif isinstance(node, ast.Import):
            names = [alias.name for alias in node.names]
        for name in names:
            assert name.split(".")[0] not in ("runtime", "execution", "paper_books", "shadow", "research", "paper_runtime")


def test_only_the_cli_imports_the_candidates_module():
    importers = []
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            if any(name.endswith("volatile_swing_candidates") for name in names):
                importers.append(path.relative_to(SRC).as_posix())
    assert set(importers) == {"cli.py"}


def _argv(world, *extra):
    kwargs = world["kwargs"]
    return [
        "volatile-swing-candidates", "--as-of", "2024-06-28", "--data-source", "fixture",
        "--snapshot", str(kwargs["snapshot_path"]), "--assets-csv", str(kwargs["assets_csv"]),
        "--earnings-csv", str(kwargs["earnings_csv"]), "--db", str(world["tmp"] / "cli.sqlite3"), *extra,
    ]


def test_cli_prints_the_report_and_persists(world, capsys):
    from trading_research.cli import main

    assert main(_argv(world, "--strategy-config", str(world["kwargs"]["strategy_config_path"]))) == 0
    out = json.loads(capsys.readouterr().out)
    assert [s["symbol"] for s in out["eligible_signals"]] == ["AAA", "BBB"]
    assert len(list_strategy_signals(connect(world["tmp"] / "cli.sqlite3"))) == 2


def test_cli_refuses_the_committed_configuration_and_exits_2(world, capsys):
    from trading_research.cli import main

    assert main(_argv(world)) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CANDIDATES_ERROR" and "STAGE_3" in error["message"]


def test_cli_reports_a_bad_earnings_csv(world, capsys):
    from trading_research.cli import main

    bad = world["tmp"] / "bad.csv"
    bad.write_text("symbol,when\nAAA,2024-01-01\n")
    argv = _argv(world, "--strategy-config", str(world["kwargs"]["strategy_config_path"]))
    argv[argv.index("--earnings-csv") + 1] = str(bad)
    assert main(argv) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "EARNINGS_CSV_ERROR"


def test_the_default_database_is_the_volatile_swing_paper_database():
    from trading_research.forward_testing.volatile_swing_candidates import DEFAULT_DB_PATH

    assert DEFAULT_DB_PATH == SRC.parents[1] / "data" / "volatile-swing-paper.sqlite3"


# ---- the candidates feed the dedicated paper book (Step 6A.3) ---------------------------------------

def test_recorded_candidates_become_paper_intents_sized_like_the_backtest(world):
    config = _config(
        world["tmp"], stage="STAGE_5_LOCAL_PAPER_BOOK", mode="paper", name="paper.yaml",
    )
    previous = _sessions(AS_OF - timedelta(days=7), AS_OF - timedelta(days=1))[-1]
    run = dict(
        data_source="fixture", conn=world["conn"], strategy_config_path=config, env={},
        snapshot_path=world["kwargs"]["snapshot_path"], now=NOW,
    )
    run_volatile_swing_paper_cycle(as_of=previous, **run)  # seeds the daily-loss baseline
    candidates = _run(world, strategy_config_path=config)
    report = run_volatile_swing_paper_cycle(as_of=AS_OF, **run)

    assert report["lifecycle"]["failure_reasons"] == []
    ranked = candidates["eligible_signals"]
    assert [o["symbol"] for o in report["entries"]["outcomes"]] == [entry["symbol"] for entry in ranked]
    assert {o["outcome"] for o in report["entries"]["outcomes"]} == {OUTCOME_INTENT_CREATED_PENDING_FILL}
    assert report["entries"]["signals_from_other_configurations"] == 0
    orders = {o["symbol"]: o for o in pb_repo.list_order_intents(world["conn"], "BASELINE")}
    assert set(orders) == {"AAA", "BBB"}
    for entry in ranked:
        # sized in rank order from the same equity: nothing is filled yet
        assert Decimal(orders[entry["symbol"]]["quantity"]) == position_size(
            Decimal("25000"), Decimal(entry["limit_reference"]), Decimal(entry["initial_stop_reference"]),
        )

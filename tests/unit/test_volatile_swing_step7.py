"""volatile_swing Step 5: tuning, freeze and run-once ledger tooling (docs/volatile-swing-plan.md Step 5).

Offline: fixture history only, throwaway git repositories under tmp_path (never the project repository),
no network, broker, model or scheduler. The operator-only steps (fetch, sweep, freeze commit, single
out-of-sample run) are never executed against real data here.
"""
from __future__ import annotations

import ast
import json
import subprocess
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path

import pytest

from trading_research.backtesting import intraday_gap_step7 as gap7
from trading_research.backtesting import volatile_swing_step7 as vs7
from trading_research.backtesting.alpaca_history import AlpacaHistoricalDataProvider, read_snapshot
from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.strategy_backtest_runner import acquire_snapshot
from trading_research.backtesting.volatile_swing_baselines import GRID_IDS, setup_of_grid_id
from trading_research.backtesting.volatile_swing_report import price_basis_snapshot_path
from trading_research.backtesting.volatile_swing_step7 import Step7Error

D = Decimal
ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "src" / "trading_research"
NOW = datetime(2026, 11, 28, tzinfo=timezone.utc)
SYMBOLS = ("AAA", "BBB", "CCC", "DELI")

ASSET_HEADER = "symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at"
EARNINGS_HEADER = "symbol,fiscal_period,report_date,timing,release_time,eps_estimate,eps_actual,source,captured_at"

IN_SAMPLE = (date(2023, 3, 1), date(2023, 12, 29))
OOS = (date(2024, 1, 2), date(2024, 6, 28))
UNIVERSE = {"min_price": D("1"), "min_dollar_volume": D("1000000"), "min_history": 30, "top_fraction": D("1")}


# ---- helpers ------------------------------------------------------------------------------------

def _row(config_id, *, trades=150, sharpe: str | None = "1.0", expectancy="5", run_id=None):
    return {
        "config_id": config_id, "setup": setup_of_grid_id(config_id), "trades": trades, "sharpe": sharpe,
        "expectancy": expectancy, "max_drawdown": "-0.05", "total_return": "0.10",
        "backtest_run_id": run_id or f"run-{config_id}", "missing_position_bars": 0,
    }


def _rows(**overrides):
    rows = []
    for index, config_id in enumerate(GRID_IDS):
        rows.append(_row(config_id, sharpe=str(D("0.1") * (index + 1)), **overrides.get(config_id, {})))
    return rows


SHA = "a" * 64
BINDINGS = {
    "snapshot_hash": "b" * 64, "price_snapshot_hash": "f" * 64, "assets_csv_sha256": SHA,
    "earnings_csv_sha256": "c" * 64, "strategy_config_sha256": "d" * 64, "symbols_sha256": "e" * 64,
}


def _summary(rows=None):
    return vs7.build_tuning_summary(
        rows if rows is not None else _rows(), bindings=BINDINGS, in_sample=IN_SAMPLE, out_of_sample=OOS,
    )


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    return repo


def _write_frozen(repo, doc, *, commit=True, name="frozen.json"):
    path = repo / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    if commit:
        _git(repo, "add", name)
        _git(repo, "commit", "-q", "-m", "freeze")
    return path


def _doc(**overrides):
    doc = {
        "schema": vs7.FROZEN_SCHEMA, "strategy_id": "volatile_swing",
        "in_sample": [IN_SAMPLE[0].isoformat(), IN_SAMPLE[1].isoformat()],
        "out_of_sample": [OOS[0].isoformat(), OOS[1].isoformat()],
        **BINDINGS,
        "setups": {"A": {"config_id": "A_rsi10_sma5"}, "B": {"config_id": "B_frac0.20_midpoint"}},
    }
    doc.update(overrides)
    return doc


# ---- grid -----------------------------------------------------------------------------------------

def test_grid_points_returns_the_ten_pre_registered_configurations_in_a_stable_order():
    points = vs7.grid_points("volatile_swing")
    assert points == GRID_IDS and len(points) == 10 and len(set(points)) == 10
    assert [setup_of_grid_id(p) for p in points].count("A") == 6
    assert [setup_of_grid_id(p) for p in points].count("B") == 4
    assert vs7.grid_points() == points
    assert points[0] == "A_rsi5_sma3" and points[-1] == "B_frac0.20_top"


def test_grid_points_refuses_an_unknown_strategy_key():
    with pytest.raises(Step7Error) as err:
        vs7.grid_points("earnings_gap_intraday")
    assert err.value.code == "INVALID_ARGUMENT"


def test_windows_are_the_pre_registered_ones():
    assert (vs7.IN_SAMPLE_START, vs7.IN_SAMPLE_END) == (date(2018, 1, 1), date(2023, 12, 31))
    assert vs7.OOS_START == date(2024, 1, 1)


# ---- winner selection -------------------------------------------------------------------------------

def test_winner_is_the_best_in_sample_sharpe_among_configurations_with_at_least_100_trades():
    rows = _rows(**{
        "A_rsi5_sma3": {"trades": 99},      # best of A on Sharpe would be A_rsi15_sma5, so make others lose
        "A_rsi15_sma5": {"trades": 99},     # highest A Sharpe, but only 99 trades: not eligible
    })
    winners = vs7.select_winners(rows)
    assert winners["A"]["config_id"] == "A_rsi15_sma3"
    assert winners["B"]["config_id"] == "B_frac0.20_top"  # highest Sharpe in B with enough trades


def test_exactly_100_trades_qualifies():
    rows = [_row(c, trades=100, sharpe="0.5") for c in GRID_IDS]
    assert vs7.select_winners(rows)["A"] is not None


def test_no_configuration_with_enough_trades_means_no_winner():
    rows = [_row(c, trades=99) for c in GRID_IDS]
    assert vs7.select_winners(rows) == {"A": None, "B": None}


def test_a_missing_sharpe_cannot_win():
    rows = [_row(c, sharpe=None) for c in GRID_IDS]
    assert vs7.select_winners(rows) == {"A": None, "B": None}


def test_a_configuration_with_stale_position_marks_cannot_win():
    # Review finding (PR 47): a delisted position valued at its last close must not pick the freeze.
    rows = [_row(c, sharpe="0.5") for c in GRID_IDS]
    rows[0] = _row(GRID_IDS[0], sharpe="3.0") | {"missing_position_bars": 2}
    rows[1] = {k: v for k, v in _row(GRID_IDS[1], sharpe="2.0").items() if k != "missing_position_bars"}
    winner = vs7.select_winners(rows)["A"]
    assert winner is not None and winner["config_id"] not in (GRID_IDS[0], GRID_IDS[1])


def test_ties_go_to_more_trades_then_grid_order():
    rows = [_row(c, sharpe="1.0", trades=120) for c in GRID_IDS]
    rows[1] = _row(GRID_IDS[1], sharpe="1.0", trades=140)
    assert vs7.select_winners(rows)["A"]["config_id"] == GRID_IDS[1]
    flat = [_row(c, sharpe="1.0", trades=120) for c in GRID_IDS]
    assert vs7.select_winners(flat)["A"]["config_id"] == GRID_IDS[0]


def test_each_setup_gets_its_own_winner():
    rows = _rows()
    for row in rows:
        if row["setup"] == "B":
            row["trades"] = 10
    winners = vs7.select_winners(rows)
    assert winners["A"] is not None and winners["B"] is None


# ---- summary, template, markdown ----------------------------------------------------------------------

def test_summary_reports_all_ten_results_in_grid_order_with_the_trade_floor_flag():
    rows = _rows(**{"A_rsi5_sma3": {"trades": 99}})
    summary = _summary(rows)
    assert [r["config_id"] for r in summary["runs"]] == list(GRID_IDS)
    flags = {r["config_id"]: r["meets_min_trades"] for r in summary["runs"]}
    assert flags["A_rsi5_sma3"] is False and flags["A_rsi5_sma5"] is True
    assert summary["split"] == "in_sample" and summary["result"] == "winner"
    assert summary["windows"]["in_sample"] == ["2023-03-01", "2023-12-29"]
    assert summary["windows"]["out_of_sample"] == ["2024-01-02", "2024-06-28"]
    assert json.dumps(summary, sort_keys=True) == json.dumps(_summary(rows), sort_keys=True)


def test_summary_requires_exactly_the_ten_configurations():
    with pytest.raises(Step7Error) as err:
        _summary(_rows()[:-1])
    assert err.value.code == "TUNING_INCOMPLETE"
    with pytest.raises(Step7Error):
        _summary(_rows() + [_row("A_rsi5_sma3")])


def test_no_winner_means_no_freeze_template_but_all_ten_results_are_still_reported():
    summary = _summary([_row(c, trades=50) for c in GRID_IDS])
    assert summary["result"] == "no winner"
    assert vs7.frozen_template(summary) is None
    markdown = vs7.tuning_markdown(summary)
    assert "no winner" in markdown.lower()
    assert all(f"`{c}`" in markdown for c in GRID_IDS)


def test_template_holds_one_configuration_per_setup_and_the_bindings(tmp_path):
    summary = _summary()
    template = vs7.frozen_template(summary)
    assert template["schema"] == vs7.FROZEN_SCHEMA
    assert {s: v["config_id"] for s, v in template["setups"].items()} == {
        "A": "A_rsi15_sma5", "B": "B_frac0.20_top",
    }
    assert template["out_of_sample"] == ["2024-01-02", "2024-06-28"]
    for key, value in BINDINGS.items():
        assert template[key] == value
    path = tmp_path / "frozen.json"
    gap7.write_json(path, template)
    loaded = vs7.load_frozen_parameters(path, require_committed=False)
    assert loaded.setups["A"].config_id == "A_rsi15_sma5" and loaded.commit == "uncommitted"
    assert loaded.out_of_sample == (OOS[0], OOS[1])


def test_template_omits_a_setup_without_a_winner():
    rows = _rows()
    for row in rows:
        if row["setup"] == "B":
            row["trades"] = 10
    template = vs7.frozen_template(_summary(rows))
    assert set(template["setups"]) == {"A"}


def test_markdown_lists_every_configuration_and_states_it_is_in_sample_research():
    markdown = vs7.tuning_markdown(_summary())
    assert all(f"`{c}`" in markdown for c in GRID_IDS)
    assert "In-sample only" in markdown and "not financial advice" in markdown.lower()


# ---- strategy config identity ---------------------------------------------------------------------------

def test_strategy_config_hash_ignores_grid_fields_and_tracks_everything_else():
    from dataclasses import replace

    from trading_research.strategies.config import load_volatile_swing_config
    from trading_research.backtesting.volatile_swing_baselines import grid_configuration

    base = load_volatile_swing_config(None)
    sha = vs7.strategy_config_sha256(base, initial_cash=D("100000"))
    assert sha == vs7.strategy_config_sha256(grid_configuration(base, "A_rsi5_sma3"), initial_cash=D("100000"))
    assert sha == vs7.strategy_config_sha256(grid_configuration(base, "B_frac0.10_top"), initial_cash=D("100000"))
    assert sha != vs7.strategy_config_sha256(replace(base, slippage_bps=D("11")), initial_cash=D("100000"))
    assert sha != vs7.strategy_config_sha256(replace(base, maximum_holding_days=4), initial_cash=D("100000"))
    assert sha != vs7.strategy_config_sha256(base, initial_cash=D("50000"))
    assert sha != vs7.strategy_config_sha256(base, initial_cash=D("100000"), universe_options={"min_price": D("5")})


# ---- frozen file: load and validation ----------------------------------------------------------------------

def test_uncommitted_frozen_file_is_refused(tmp_path):
    path = _write_frozen(_repo(tmp_path), _doc(), commit=False)
    with pytest.raises(Step7Error) as err:
        vs7.load_frozen_parameters(path)
    assert err.value.code == "FROZEN_PARAMETERS_NOT_COMMITTED"


def test_modified_frozen_file_is_refused_until_recommitted(tmp_path):
    repo = _repo(tmp_path)
    path = _write_frozen(repo, _doc())
    assert len(vs7.load_frozen_parameters(path).commit) == 40
    path.write_text(json.dumps(_doc(setups={"A": {"config_id": "A_rsi5_sma3"}})), encoding="utf-8")
    with pytest.raises(Step7Error) as err:
        vs7.load_frozen_parameters(path)
    assert err.value.code == "FROZEN_PARAMETERS_NOT_COMMITTED"


def test_committed_frozen_file_loads_with_its_commit_and_sha(tmp_path):
    path = _write_frozen(_repo(tmp_path), _doc())
    frozen = vs7.load_frozen_parameters(path)
    assert frozen.sha256 == gap7.file_sha256(path) and len(frozen.commit) == 40
    assert frozen.setups["B"].config_id == "B_frac0.20_midpoint"
    assert frozen.in_sample == (IN_SAMPLE[0], IN_SAMPLE[1])
    assert frozen.snapshot_hash == BINDINGS["snapshot_hash"]
    assert frozen.price_snapshot_hash == BINDINGS["price_snapshot_hash"]


@pytest.mark.parametrize("override", [
    {"schema": "something-else/v1"},
    {"strategy_id": "mean_reversion"},
    {"snapshot_hash": "xyz"},
    {"price_snapshot_hash": None},
    {"assets_csv_sha256": None},
    {"earnings_csv_sha256": "C" * 64},
    {"strategy_config_sha256": "short"},
    {"symbols_sha256": 5},
    {"setups": {}},
    {"setups": {"A": {"config_id": "B_frac0.10_top"}}},        # config belongs to the other setup
    {"setups": {"A": {"config_id": "A_rsi99_sma3"}}},          # off the grid
    {"setups": {"C": {"config_id": "A_rsi5_sma3"}}},           # unknown setup
    {"setups": {"A": "A_rsi5_sma3"}},                          # malformed entry
    {"in_sample": ["2018-01-01", "2024-02-01"]},               # in-sample reaches the OOS window
    {"out_of_sample": ["2023-12-31", "2024-06-28"]},           # OOS starts before 2024-01-01
    {"out_of_sample": ["2024-01-02", "2023-12-01"]},           # ends before it starts
    {"in_sample": ["2018-01-01"]},
])
def test_malformed_frozen_files_are_refused(tmp_path, override):
    path = tmp_path / "frozen.json"
    path.write_text(json.dumps(_doc(**override)), encoding="utf-8")
    with pytest.raises(Step7Error) as err:
        vs7.load_frozen_parameters(path, require_committed=False)
    assert err.value.code == "FROZEN_PARAMETERS_INVALID"


def test_unreadable_frozen_file_is_refused(tmp_path):
    with pytest.raises(Step7Error) as err:
        vs7.load_frozen_parameters(tmp_path / "missing.json", require_committed=False)
    assert err.value.code == "FROZEN_PARAMETERS_INVALID"


# ---- run-once ledger ----------------------------------------------------------------------------------------

def _entry(run_id="run-1", config_id="A_rsi10_sma5"):
    return {"run_id": run_id, "config_id": config_id}


def test_ledger_path_sits_next_to_the_frozen_file_and_uses_its_own_schema(tmp_path):
    frozen = tmp_path / "volatile-swing-frozen.json"
    assert vs7.ledger_path(frozen) == tmp_path / "volatile-swing-frozen.oos-ledger.json"
    vs7.reserve_oos_run(frozen, "A", _entry())
    doc = json.loads(vs7.ledger_path(frozen).read_text())
    assert doc["schema"] == vs7.LEDGER_SCHEMA != gap7.LEDGER_SCHEMA
    assert doc["runs"]["A"]["status"] == "pending"


def test_a_second_out_of_sample_run_is_refused_after_the_first_is_committed(tmp_path):
    frozen = tmp_path / "frozen.json"
    vs7.reserve_oos_run(frozen, "A", _entry())
    vs7.commit_oos_run(frozen, "A", _entry())
    assert json.loads(vs7.ledger_path(frozen).read_text())["runs"]["A"]["status"] == "committed"
    for entry in (_entry(), _entry("run-2", "A_rsi5_sma3")):  # identical and different
        with pytest.raises(Step7Error) as err:
            vs7.reserve_oos_run(frozen, "A", entry)
        assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"


def test_a_different_configuration_for_the_same_setup_is_refused_while_pending(tmp_path):
    frozen = tmp_path / "frozen.json"
    vs7.reserve_oos_run(frozen, "A", _entry())
    with pytest.raises(Step7Error) as err:
        vs7.reserve_oos_run(frozen, "A", _entry("run-2", "A_rsi5_sma3"))
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"
    vs7.reserve_oos_run(frozen, "A", _entry())  # the interrupted identical run may complete
    vs7.commit_oos_run(frozen, "A", _entry())


def test_setups_are_reserved_independently(tmp_path):
    frozen = tmp_path / "frozen.json"
    vs7.reserve_oos_run(frozen, "A", _entry())
    vs7.commit_oos_run(frozen, "A", _entry())
    vs7.reserve_oos_run(frozen, "B", _entry("run-b", "B_frac0.10_top"))
    runs = json.loads(vs7.ledger_path(frozen).read_text())["runs"]
    assert runs["A"]["status"] == "committed" and runs["B"]["status"] == "pending"


def test_committing_without_a_reservation_is_refused(tmp_path):
    with pytest.raises(Step7Error) as err:
        vs7.commit_oos_run(tmp_path / "frozen.json", "A", _entry())
    assert err.value.code == "OOS_LEDGER_INVALID"


def test_the_ledger_is_not_accepted_under_the_intraday_gap_schema(tmp_path):
    frozen = tmp_path / "frozen.json"
    gap7.reserve_run(frozen, "orb", {"run_id": "x"})
    with pytest.raises(Step7Error) as err:
        vs7.reserve_oos_run(frozen, "A", _entry())
    assert err.value.code == "OOS_LEDGER_INVALID"


def test_the_intraday_gap_ledger_keeps_its_original_semantics(tmp_path):
    frozen = tmp_path / "frozen.json"
    gap7.reserve_run(frozen, "orb", {"run_id": "x"})
    gap7.commit_run(frozen, "orb", {"run_id": "x"})
    gap7.reserve_run(frozen, "orb", {"run_id": "x"})  # identical committed run still re-publishes
    with pytest.raises(Step7Error):
        gap7.reserve_run(frozen, "orb", {"run_id": "y"})
    assert json.loads(gap7.ledger_path(frozen).read_text())["schema"] == gap7.LEDGER_SCHEMA


# ---- fixture world: sweep, OOS, CLI -----------------------------------------------------------------------------

def _write_inputs(tmp_path):
    assets = tmp_path / "assets.csv"
    assets.write_text("\n".join([
        ASSET_HEADER,
        *(f"{s},{s} Corp,NYSE,active,us_equity,True,True,True,True,,2026-11-28T00:00:00+00:00" for s in ("AAA", "BBB", "CCC")),
        "DELI,Delisted Corp,NYSE,inactive,us_equity,False,False,False,False,,2026-11-28T00:00:00+00:00",
    ]) + "\n")
    earnings = tmp_path / "earnings.csv"
    earnings.write_text("\n".join([
        EARNINGS_HEADER,
        *(f"{s},2022Q3,2022-11-10,am,07:00,1.00,1.10,fixture,2022-11-10T10:00:00+00:00" for s in ("AAA", "BBB", "CCC")),
    ]) + "\n")
    return assets, earnings


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp("vs7_world")
    assets, earnings = _write_inputs(tmp_path)
    snapshot = tmp_path / "snapshot.json"
    # One snapshot pair (split-adjusted and its unadjusted companion) that spans the in-sample AND the
    # out-of-sample window, as the operator's fetch does.
    for path, adjustment in ((snapshot, "split"), (price_basis_snapshot_path(snapshot), "raw")):
        acquire_snapshot(
            data_source="fixture", snapshot_path=path, symbols=tuple(sorted({*SYMBOLS, "SPY"})),
            start=IN_SAMPLE[0], end=OOS[1], adjustment=adjustment, env={}, now=NOW,
        )
    common = dict(
        strategy_config_path=None, initial_cash=D("100000"), data_source="fixture", snapshot_path=snapshot,
        asset_meta_path=assets, earnings_csv_path=earnings, universe_options=UNIVERSE, env={}, now=NOW,
    )
    sweep = vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **common)
    return {"dir": tmp_path, "common": common, "sweep": sweep, "assets": assets, "earnings": earnings,
            "snapshot": snapshot}


def test_sweep_runs_exactly_the_ten_grid_configurations_in_sample(world):
    rows = world["sweep"].rows
    assert [r["config_id"] for r in rows] == list(GRID_IDS)
    assert all({"trades", "sharpe", "expectancy", "max_drawdown", "backtest_run_id"} <= set(r) for r in rows)
    assert world["sweep"].bindings["snapshot_hash"]
    assert set(world["sweep"].bindings) == set(BINDINGS)


def test_sweep_binds_the_unadjusted_price_snapshot_the_universe_screen_reads(world, monkeypatch):
    price_path = price_basis_snapshot_path(world["snapshot"])
    assert price_path == world["snapshot"].with_name("snapshot.raw.json")
    raw = read_snapshot(price_path)
    assert raw.adjustment == "raw"
    assert world["sweep"].bindings["price_snapshot_hash"] == raw.content_hash
    assert world["sweep"].bindings["snapshot_hash"] == read_snapshot(world["snapshot"]).content_hash
    seen = {}
    original = vs7.screen_universe

    def spy(*args, **kwargs):
        seen["price_bars"] = kwargs["price_bars_by_symbol"]
        return original(*args, **kwargs)

    monkeypatch.setattr(vs7, "screen_universe", spy)
    vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **world["common"])
    assert set(seen["price_bars"]) == set(SYMBOLS)
    assert all(b.source_id.endswith(":raw") for bars in seen["price_bars"].values() for b in bars)
    assert max(b.session_date for bars in seen["price_bars"].values() for b in bars) <= IN_SAMPLE[1]


def test_sweep_takes_a_raw_snapshot_elsewhere_and_the_v2_screening_profile(world, tmp_path):
    moved = tmp_path / "unadjusted.json"
    moved.write_bytes(price_basis_snapshot_path(world["snapshot"]).read_bytes())
    profile = Path(__file__).resolve().parents[2] / "config" / "screening.volatile_swing_v2.yaml"
    again = vs7.run_in_sample_sweep(
        symbols=SYMBOLS, in_sample=IN_SAMPLE, raw_snapshot_path=moved, screening_config_path=profile,
        **world["common"],
    )
    base = world["sweep"]
    assert again.price_floor_basis == base.price_floor_basis == "raw"
    assert again.bindings["price_snapshot_hash"] == base.bindings["price_snapshot_hash"]
    assert again.bindings["strategy_config_sha256"] != base.bindings["strategy_config_sha256"]

    summary = vs7.build_tuning_summary(
        again.rows, bindings=again.bindings, in_sample=IN_SAMPLE, out_of_sample=OOS,
        price_floor_basis=again.price_floor_basis,
    )
    assert summary["price_floor_basis"] == "raw" and "Price floor basis: raw" in vs7.tuning_markdown(summary)
    assert "price_floor_basis" not in (vs7.frozen_template(summary) or {})


def test_sweep_is_repeatable(world):
    again = vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **world["common"])
    assert again.rows == world["sweep"].rows and again.bindings == world["sweep"].bindings


def test_sweep_never_reads_a_bar_after_the_in_sample_end(world, monkeypatch):
    seen = {"max_end": date.min, "max_bar": date.min, "calls": 0}
    original = AlpacaHistoricalDataProvider.bars

    def recording(self, *, symbol, start, end, as_of):
        found = original(self, symbol=symbol, start=start, end=end, as_of=as_of)
        seen["calls"] += 1
        seen["max_end"] = max(seen["max_end"], end)
        if found:
            seen["max_bar"] = max(seen["max_bar"], found[-1].session_date)
        return found

    monkeypatch.setattr(AlpacaHistoricalDataProvider, "bars", recording)
    # The snapshot on disk DOES hold out-of-sample bars (the fixture fetch ran to OOS[1]).
    on_disk = read_snapshot(world["snapshot"])
    assert max(b.session_date for b in on_disk.bars_by_symbol["AAA"]) > IN_SAMPLE[1]
    seen.update(max_end=date.min, max_bar=date.min, calls=0)
    vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **world["common"])
    assert seen["calls"] > 0
    assert seen["max_end"] <= IN_SAMPLE[1]
    assert seen["max_bar"] <= IN_SAMPLE[1]


def test_sweep_results_do_not_change_when_out_of_sample_bars_change(world, tmp_path):
    """A snapshot that ends at the in-sample end gives the same results as one that runs on to the OOS end."""
    short = tmp_path / "short.json"
    acquire_snapshot(
        data_source="fixture", snapshot_path=short, symbols=tuple(sorted({*SYMBOLS, "SPY"})),
        start=IN_SAMPLE[0], end=IN_SAMPLE[1], adjustment="split", env={}, now=NOW,
    )
    common = {**world["common"], "snapshot_path": short}
    trimmed = vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **common)

    def figures(rows):  # run IDs embed the snapshot hash, which differs between the two files
        return [{k: v for k, v in row.items() if k != "backtest_run_id"} for row in rows]

    assert figures(trimmed.rows) == figures(world["sweep"].rows)


def test_sweep_refuses_an_in_sample_window_that_reaches_2024(world):
    with pytest.raises(Step7Error) as err:
        vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=(IN_SAMPLE[0], date(2024, 1, 31)), **world["common"])
    assert err.value.code == "IN_SAMPLE_WINDOW_INVALID"
    with pytest.raises(Step7Error):
        vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=(date(2023, 6, 1), date(2023, 5, 1)), **world["common"])


def test_sweep_and_oos_never_fetch_a_missing_alpaca_snapshot(tmp_path):
    assets, earnings = _write_inputs(tmp_path)
    missing = tmp_path / "missing-snapshot.json"
    common = dict(
        strategy_config_path=None, initial_cash=D("100000"), data_source="alpaca", snapshot_path=missing,
        asset_meta_path=assets, earnings_csv_path=earnings, env={}, now=NOW,
    )
    with pytest.raises(Step7Error) as err:
        vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **common)
    assert err.value.code == "SNAPSHOT_MISSING"
    assert not missing.exists()


def test_sweep_never_fetches_a_missing_unadjusted_companion(world, tmp_path):
    split_only = tmp_path / "split-only.json"
    split_only.write_bytes(world["snapshot"].read_bytes())
    common = dict(world["common"], data_source="alpaca", snapshot_path=split_only)
    with pytest.raises(Step7Error) as err:
        vs7.run_in_sample_sweep(symbols=SYMBOLS, in_sample=IN_SAMPLE, **common)
    assert err.value.code == "SNAPSHOT_MISSING" and "unadjusted" in str(err.value)
    assert not price_basis_snapshot_path(split_only).exists()


def test_sweep_is_a_backtest_whatever_the_configured_mode_says(tmp_path, world):
    # Step 6 (amendment A1): shadow and paper are valid modes; the in-sample sweep reads only the scanner
    # settings, so its results do not depend on the mode.
    from trading_research.strategies.config import DEFAULT_STRATEGY_CONFIG_PATH

    text = DEFAULT_STRATEGY_CONFIG_PATH.read_text().replace(
        "  volatile_swing:\n    mode: backtest", "  volatile_swing:\n    mode: paper", 1,
    )
    path = tmp_path / "strategies.yaml"
    path.write_text(text)
    again = vs7.run_in_sample_sweep(
        symbols=SYMBOLS, in_sample=IN_SAMPLE, **{**world["common"], "strategy_config_path": path},
    )
    assert again.rows == world["sweep"].rows


def test_write_tuning_outputs_writes_summary_markdown_and_a_template_only_with_a_winner(tmp_path, world):
    out = tmp_path / "reports"
    summary = vs7.build_tuning_summary(
        world["sweep"].rows, bindings=world["sweep"].bindings, in_sample=IN_SAMPLE, out_of_sample=OOS,
    )
    paths = vs7.write_tuning_outputs(summary, out)
    assert Path(paths["summary_json"]).exists() and Path(paths["summary_markdown"]).exists()
    assert (paths["frozen_template"] is None) == (vs7.frozen_template(summary) is None)
    # Force a winner and a non-winner and check the template file follows.
    winner = vs7.write_tuning_outputs(_summary(), tmp_path / "w")
    assert Path(winner["frozen_template"]).exists()
    loser = vs7.write_tuning_outputs(_summary([_row(c, trades=1) for c in GRID_IDS]), tmp_path / "l")
    assert loser["frozen_template"] is None and not (tmp_path / "l" / vs7.TEMPLATE_NAME).exists()


def test_a_no_winner_resweep_removes_the_earlier_template_from_a_reused_directory(tmp_path):
    out = tmp_path / "reports"
    winner = vs7.write_tuning_outputs(_summary(), out)
    assert Path(winner["frozen_template"]).exists()
    loser = vs7.write_tuning_outputs(_summary([_row(c, trades=1) for c in GRID_IDS]), out)
    assert loser["frozen_template"] is None
    assert not (out / vs7.TEMPLATE_NAME).exists()


def _frozen_for_world(world, repo, *, setups=None, commit=True, **overrides):
    b = world["sweep"].bindings
    doc = _doc(
        in_sample=[IN_SAMPLE[0].isoformat(), IN_SAMPLE[1].isoformat()], **b,
        setups=setups or {"A": {"config_id": "A_rsi10_sma5"}, "B": {"config_id": "B_frac0.20_midpoint"}},
    )
    doc.update(overrides)
    return _write_frozen(repo, doc, commit=commit)


def _oos(world, frozen, report_dir, **kw):
    options = {"symbols": SYMBOLS, "random_runs": 3, "random_seed": 5, **world["common"], **kw}
    return vs7.run_out_of_sample(frozen_path=frozen, report_dir=report_dir, **options)


def test_out_of_sample_runs_once_publishes_reports_and_records_the_ledger(world, tmp_path):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo)
    result = _oos(world, frozen, tmp_path / "out")
    assert set(result["setups"]) == {"A", "B"}
    assert Path(result["report_json"]).exists() and Path(result["report_markdown"]).exists()
    report = json.loads(Path(result["report_json"]).read_text())
    assert report["windows"]["out_of_sample"] == ["2024-01-02", "2024-06-28"]
    assert sorted(report["strategy_config"]["frozen_config_ids"]) == ["A_rsi10_sma5", "B_frac0.20_midpoint"]
    ledger = json.loads(vs7.ledger_path(frozen).read_text())
    assert ledger["schema"] == vs7.LEDGER_SCHEMA
    for setup in ("A", "B"):
        entry = ledger["runs"][setup]
        assert entry["status"] == "committed" and entry["run_id"] == result["setups"][setup]["run_id"]
        assert entry["frozen_parameters_sha256"] == gap7.file_sha256(frozen)
        assert len(entry["frozen_parameters_commit"]) == 40


def test_a_second_out_of_sample_run_is_refused_and_publishes_nothing(world, tmp_path):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo)
    _oos(world, frozen, tmp_path / "first")
    with pytest.raises(Step7Error) as err:
        _oos(world, frozen, tmp_path / "second")
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"
    assert not (tmp_path / "second").exists()


class _Interrupted(Exception):
    pass


def test_an_identical_run_interrupted_between_setup_commits_can_complete_once(world, tmp_path, monkeypatch):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo)
    real_commit = vs7.commit_oos_run

    def fail_on_b(path, setup, entry):
        if setup == "B":
            raise _Interrupted("interrupted after A committed")
        real_commit(path, setup, entry)

    monkeypatch.setattr(vs7, "commit_oos_run", fail_on_b)
    with pytest.raises(_Interrupted):
        _oos(world, frozen, tmp_path / "first")
    ledger = json.loads(vs7.ledger_path(frozen).read_text())
    assert ledger["runs"]["A"]["status"] == "committed" and ledger["runs"]["B"]["status"] == "pending"
    committed_a = dict(ledger["runs"]["A"])

    monkeypatch.setattr(vs7, "commit_oos_run", real_commit)
    result = _oos(world, frozen, tmp_path / "first")  # the identical run completes B
    ledger = json.loads(vs7.ledger_path(frozen).read_text())
    assert ledger["runs"]["A"] == committed_a  # A is not committed a second time
    assert ledger["runs"]["B"]["status"] == "committed"
    assert ledger["runs"]["B"]["run_id"] == result["setups"]["B"]["run_id"]
    with pytest.raises(Step7Error) as err:
        _oos(world, frozen, tmp_path / "again")
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"


def test_a_different_run_cannot_complete_an_interrupted_pair(world, tmp_path):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo)
    entries = {"A": {"run_id": "a-1"}, "B": {"run_id": "b-1"}}
    assert vs7.reserve_oos_runs(frozen, entries) == ("A", "B")
    vs7.commit_oos_run(frozen, "A", entries["A"])
    with pytest.raises(Step7Error) as err:
        vs7.reserve_oos_runs(frozen, {"A": {"run_id": "a-1"}, "B": {"run_id": "b-2"}})
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"
    assert vs7.reserve_oos_runs(frozen, entries) == ("B",)


def test_a_different_seed_cannot_be_used_to_rerun_a_setup(world, tmp_path):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo, setups={"A": {"config_id": "A_rsi10_sma5"}})
    _oos(world, frozen, tmp_path / "first")
    with pytest.raises(Step7Error) as err:
        _oos(world, frozen, tmp_path / "second", random_seed=6)
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"


def test_a_refreezing_to_a_different_config_for_a_committed_setup_is_refused(world, tmp_path):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo, setups={"A": {"config_id": "A_rsi10_sma5"}})
    _oos(world, frozen, tmp_path / "first")
    _frozen_for_world(world, repo, setups={"A": {"config_id": "A_rsi5_sma3"}})  # new commit, same ledger
    _git(repo, "add", "frozen.json")
    with pytest.raises(Step7Error) as err:
        _oos(world, frozen, tmp_path / "second")
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN"


def test_an_uncommitted_frozen_file_is_refused_before_anything_is_written(world, tmp_path):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo, commit=False)
    with pytest.raises(Step7Error) as err:
        _oos(world, frozen, tmp_path / "out")
    assert err.value.code == "FROZEN_PARAMETERS_NOT_COMMITTED"
    assert not (tmp_path / "out").exists() and not vs7.ledger_path(frozen).exists()


@pytest.mark.parametrize("override,field", [
    ({"earnings_csv_sha256": "0" * 64}, "earnings"),
    ({"assets_csv_sha256": "0" * 64}, "asset"),
    ({"strategy_config_sha256": "0" * 64}, "strategy"),
    ({"snapshot_hash": "0" * 64}, "snapshot"),
    ({"price_snapshot_hash": "0" * 64}, "unadjusted price snapshot"),
    ({"symbols_sha256": "0" * 64}, "symbol"),
])
def test_out_of_sample_refuses_inputs_that_differ_from_the_frozen_bindings(world, tmp_path, override, field):
    repo = _repo(tmp_path)
    frozen = _frozen_for_world(world, repo, **override)
    with pytest.raises(Step7Error) as err:
        _oos(world, frozen, tmp_path / "out")
    assert err.value.code == "FROZEN_PARAMETERS_MISMATCH" and field in str(err.value)
    assert not (tmp_path / "out").exists() and not vs7.ledger_path(frozen).exists()


def test_out_of_sample_window_comes_only_from_the_frozen_file():
    import inspect

    assert "out_of_sample" not in inspect.signature(vs7.run_out_of_sample).parameters
    assert "in_sample" not in inspect.signature(vs7.run_out_of_sample).parameters


def test_cli_sweep_writes_the_tuning_outputs_from_fixture_data(world, tmp_path, capsys):
    code = vs7.main([
        "sweep", "--data-source", "fixture", "--snapshot", str(world["snapshot"]),
        "--assets-csv", str(world["assets"]), "--earnings-csv", str(world["earnings"]),
        "--in-sample-start", IN_SAMPLE[0].isoformat(), "--in-sample-end", IN_SAMPLE[1].isoformat(),
        "--freeze-date", OOS[1].isoformat(), "--report-dir", str(tmp_path / "r"),
        "--min-price", "1", "--min-dollar-volume", "1000000", "--min-history", "30", "--top-fraction", "1",
    ], env={})
    out = json.loads(capsys.readouterr().out)
    assert code == 0 and out["result"] in {"winner", "no winner"} and len(out["runs"]) == 10
    assert (tmp_path / "r" / vs7.SUMMARY_JSON_NAME).exists()


def test_cli_reports_curated_errors_as_json_with_a_nonzero_exit(tmp_path, capsys):
    code = vs7.main(["check-freeze", "--frozen-params", str(tmp_path / "missing.json")], env={})
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["error"]["code"] == "FROZEN_PARAMETERS_INVALID"


def test_cli_check_freeze_confirms_a_committed_file(tmp_path, capsys):
    path = _write_frozen(_repo(tmp_path), _doc())
    assert vs7.main(["check-freeze", "--frozen-params", str(path)], env={}) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["committed"] is True and out["setups"] == {"A": "A_rsi10_sma5", "B": "B_frac0.20_midpoint"}


def test_cli_fetch_without_credentials_fails_before_creating_a_snapshot(tmp_path, capsys):
    assets, _ = _write_inputs(tmp_path)
    snapshot = tmp_path / "snap.json"
    code = vs7.main([
        "fetch", "--assets-csv", str(assets), "--snapshot", str(snapshot),
        "--start", "2018-01-01", "--freeze-date", "2026-11-28",
    ], env={})
    out = json.loads(capsys.readouterr().out)
    assert code == 2 and "ALPACA_MARKET_DATA" in out["error"]["message"]
    assert not snapshot.exists()


def test_cli_fetch_refuses_to_overwrite_an_existing_snapshot(tmp_path, capsys):
    assets, _ = _write_inputs(tmp_path)
    snapshot = tmp_path / "snap.json"
    snapshot.write_text("{}")
    code = vs7.main([
        "fetch", "--assets-csv", str(assets), "--snapshot", str(snapshot),
        "--start", "2018-01-01", "--freeze-date", "2026-11-28",
    ], env={"ALPACA_MARKET_DATA_API_KEY": "k", "ALPACA_MARKET_DATA_API_SECRET": "s"})
    assert code == 2 and json.loads(capsys.readouterr().out)["error"]["code"] == "SNAPSHOT_EXISTS"
    assert snapshot.read_text() == "{}"


def test_fetch_symbols_are_the_common_stock_candidates_in_the_asset_export(tmp_path):
    from trading_research.backtesting.volatile_universe import load_asset_meta

    assets = tmp_path / "assets.csv"
    assets.write_text("\n".join([
        ASSET_HEADER,
        "AAA,AAA Corp,NYSE,active,us_equity,True,True,True,True,,2026-11-28T00:00:00+00:00",
        "DELI,Delisted Corp,NASDAQ,inactive,us_equity,False,False,False,False,,2026-11-28T00:00:00+00:00",
        "QQQX,Some ETF Trust,NASDAQ,active,us_equity,True,True,True,True,,2026-11-28T00:00:00+00:00",
        "OTCX,Otc Corp,OTC,active,us_equity,True,True,True,True,,2026-11-28T00:00:00+00:00",
    ]) + "\n")
    assert vs7.candidate_symbols(load_asset_meta(assets)) == ("AAA", "DELI")


# ---- delisted names in a snapshot (opt-in; every other symbol is checked as before) --------------------------------------

class _StubClient:
    def __init__(self, bars):
        self._bars = bars

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        return tuple(b for b in self._bars.get(symbol, []) if start <= b.session_date <= end)


def _price_bar(symbol, day, close="100"):
    from trading_research.evidence_providers.models import PriceBar

    c = D(close)
    return PriceBar(symbol=symbol, session_date=day, open=c, high=c + 1, low=c - 1, close=c, volume=1000,
                    adjusted=True, provider="alpaca-data")


_DAY1, _DAY2 = date(2025, 11, 26), date(2025, 11, 28)
_AS_OF = datetime(2025, 12, 31, 23, 59, 59, tzinfo=timezone.utc)


def _delisting_client():
    return _StubClient({
        "AAA": [_price_bar("AAA", _DAY1), _price_bar("AAA", _DAY2)],
        "DELI": [_price_bar("DELI", _DAY1)],  # delisted after the first session
    })


def test_a_delisted_symbol_may_end_early_only_when_exempted():
    from trading_research.backtesting.alpaca_history import fetch_snapshot

    kwargs = dict(symbols=("AAA", "DELI"), start=_DAY1, end=_DAY2, adjustment="split", as_of=_AS_OF, warmup_sessions=0)
    with pytest.raises(BacktestError, match="DELI"):
        fetch_snapshot(_delisting_client(), **kwargs)
    snapshot = fetch_snapshot(_delisting_client(), delisted=("DELI",), **kwargs)
    assert snapshot.symbols == ("AAA", "DELI") and snapshot.bars_by_symbol["DELI"][-1].session_date == _DAY1


def test_the_exemption_does_not_cover_other_symbols():
    from trading_research.backtesting.alpaca_history import fetch_snapshot

    client = _StubClient({"AAA": [_price_bar("AAA", _DAY1)], "DELI": [_price_bar("DELI", _DAY1)]})
    with pytest.raises(BacktestError, match="AAA"):
        fetch_snapshot(client, symbols=("AAA", "DELI"), start=_DAY1, end=_DAY2, adjustment="split", as_of=_AS_OF,
                       warmup_sessions=0, delisted=("DELI",))


def test_a_delisted_symbol_with_no_history_in_range_is_left_out_not_fatal():
    from trading_research.backtesting.alpaca_history import fetch_snapshot

    client = _StubClient({"AAA": [_price_bar("AAA", _DAY1), _price_bar("AAA", _DAY2)]})
    kwargs = dict(symbols=("AAA", "GONE"), start=_DAY1, end=_DAY2, adjustment="split", as_of=_AS_OF, warmup_sessions=0)
    with pytest.raises(BacktestError, match="GONE"):
        fetch_snapshot(client, **kwargs)
    assert fetch_snapshot(client, delisted=("GONE",), **kwargs).symbols == ("AAA",)


def test_a_stored_snapshot_with_a_delisted_name_reloads_only_with_the_exemption(tmp_path):
    from trading_research.backtesting.alpaca_history import load_or_fetch_snapshot

    path = tmp_path / "snap.json"
    kwargs = dict(symbols=("AAA", "DELI", "GONE"), start=_DAY1, end=_DAY2, adjustment="split", as_of=_AS_OF,
                  warmup_sessions=0)
    exempt = ("DELI", "GONE")
    fetched = load_or_fetch_snapshot(path, client_factory=_delisting_client, delisted=exempt, **kwargs)
    again = load_or_fetch_snapshot(path, client_factory=lambda: (_ for _ in ()).throw(AssertionError("no refetch")),
                                   delisted=exempt, **kwargs)
    assert again.content_hash == fetched.content_hash
    with pytest.raises(BacktestError):
        load_or_fetch_snapshot(path, client_factory=_delisting_client, **kwargs)


def test_default_snapshot_checks_are_unchanged_for_other_callers():
    import inspect

    from trading_research.backtesting.alpaca_history import fetch_snapshot, load_or_fetch_snapshot

    for fn in (fetch_snapshot, load_or_fetch_snapshot, acquire_snapshot):
        assert inspect.signature(fn).parameters["delisted"].default == ()


def test_delisted_symbols_are_the_inactive_candidates_of_the_export(tmp_path):
    from trading_research.backtesting.volatile_universe import load_asset_meta

    assets, _ = _write_inputs(tmp_path)
    assert vs7.delisted_symbols(load_asset_meta(assets)) == ("DELI",)


# ---- safety and scope ----------------------------------------------------------------------------------------------

FORBIDDEN_IMPORT_PARTS = (
    "anthropic", "openai", "requests", "httpx", "urllib", "socket", "broker", "scheduler",
    "forward_testing", "runtime", "llm", "paper",
)


def test_step7_module_imports_no_broker_model_scheduler_or_network_code():
    tree = ast.parse((SRC / "backtesting" / "volatile_swing_step7.py").read_text())
    imported = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imported.append(("." * node.level) + (node.module or ""))
            imported += [alias.name for alias in node.names]
    assert [n for n in imported if any(part in n.lower() for part in FORBIDDEN_IMPORT_PARTS)] == []


def test_step7_module_is_not_reachable_from_the_generic_runner_selector_or_paper_bridge():
    for relative in ("strategies/selector.py", "paper_books/strategy_bridge.py",
                     "backtesting/strategy_backtest_runner.py", "cli.py"):
        assert "volatile_swing_step7" not in (SRC / relative).read_text()


def test_volatile_swing_is_still_not_a_supported_generic_strategy():
    from trading_research.backtesting.strategy_backtest_runner import SUPPORTED_STRATEGIES

    assert "volatile_swing" not in SUPPORTED_STRATEGIES


def test_the_backtest_error_type_is_not_leaked_for_curated_refusals():
    assert issubclass(Step7Error, ValueError) and not issubclass(Step7Error, BacktestError)


# ---- runbook and plan -------------------------------------------------------------------------------------------------

RUNBOOK = ROOT / "docs" / "runbooks" / "strategy-backtesting.md"
PLAN = ROOT / "docs" / "volatile-swing-plan.md"


def _runbook_section():
    text = RUNBOOK.read_text()
    start = text.index("## volatile_swing tuning, freeze and single out-of-sample run (volatile-swing Step 5)")
    nxt = text.find("\n## ", start + 1)
    return text[start: nxt if nxt != -1 else len(text)]


def test_runbook_gives_the_exact_operator_commands_and_says_claude_does_not_run_them():
    section = _runbook_section()
    for needle in (
        "scripts/volatile_swing_step7.py fetch", "scripts/volatile_swing_step7.py sweep",
        "scripts/volatile_swing_step7.py check-freeze", "scripts/volatile_swing_step7.py oos",
        "git add config/volatile-swing-frozen.json", "git commit",
        "data/alpaca-assets.csv", "2018-01-01", "2023-12-31", "2024-01-01",
    ):
        assert needle in section, needle
    lowered = section.lower()
    assert "operator" in lowered and "claude does not run" in lowered
    assert "section 5.1" in lowered and "one out-of-sample run" in lowered


def test_plan_section_5_1_records_the_in_sample_sweep_and_leaves_the_oos_run_unspent():
    text = PLAN.read_text()
    section = text[text.index("#### 5.1 Step 5 results"):text.index("### Step 6")]
    assert "In-sample sweep, 2026-12-03" in section and "Not frozen; the out-of-sample run was not\ntaken" in section
    oos_table = section[section.index("| Setup | Frozen commit"):]
    assert oos_table.strip().count("\n") == 1  # header and separator only: no out-of-sample result recorded
    body = text[text.index("## 5. Build steps"):text.index("## 6. Acceptance gate")]
    assert body.lower().count("implemented, pending operator run") >= 4
    step_1 = body[body.index("### Step 1"):body.index("### Step 2")]
    assert "TODO" not in step_1 and "probed 2026-11-29" in step_1  # operator recorded the coverage counts
    assert "volatile_swing_step7" in body or "strategy-backtesting.md#volatile_swing-tuning" in body


def test_index_entry_stays_accurate():
    index = (ROOT / "docs" / "INDEX.md").read_text()
    line = next(l for l in index.splitlines() if "volatile-swing-plan.md" in l)
    assert "Proposed" in line

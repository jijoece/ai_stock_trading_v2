"""volatile-swing v2 sweep, freeze and run-once holdout (docs/volatile-swing-v2-research-plan.md R4-R6).

Offline: synthetic fixture snapshots, throwaway git repositories under tmp_path (never the project
repository), no network, broker, model or scheduler. Nothing here runs against real data.
"""
from __future__ import annotations

import copy
import json
import subprocess
from dataclasses import replace
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from trading_research.backtesting import volatile_swing_step7 as vs7
from trading_research.backtesting import volatile_swing_v2 as v2
from trading_research.backtesting.alpaca_history import fetch_snapshot, write_snapshot
from trading_research.backtesting.configuration import BacktestConfiguration
from trading_research.backtesting.data_provider import FixtureHistoricalDataProvider
from trading_research.backtesting.engine import run_backtest
from trading_research.backtesting.fixture_history import FIXTURE_PROVIDER
from trading_research.backtesting.models import BacktestError, EntrySignal, HistoricalBar
from trading_research.backtesting.research_trials import REGISTERED_VARIANTS, TRIAL_KEYS, read_trials
from trading_research.backtesting.volatile_swing_report import price_basis_snapshot_path
from trading_research.backtesting.volatile_swing_step7 import Step7Error
from trading_research.evaluation.market_calendar import is_trading_day, regular_session_close
from trading_research.evidence_providers.models import PriceBar
from trading_research.strategies.config import DEFAULT_STRATEGY_CONFIG_PATH

D = Decimal
NOW = datetime(2026, 11, 28, tzinfo=timezone.utc)
SYMBOLS = ("AAA", "BBB", "CCC", "EEE", "FFF", "GGG", "HHH", "III", "JJJ", "KKK", "LLL", "MMM")
IN_SAMPLE = (date(2023, 3, 1), date(2023, 7, 31))
HOLDOUT_END = date(2024, 3, 28)
ORIGIN = date(2022, 1, 3)
RANDOM_RUNS = 3


# ---- synthetic inputs ---------------------------------------------------------------------------

def _sessions(start: date, end: date) -> list[date]:
    return [date.fromordinal(n) for n in range(start.toordinal(), end.toordinal() + 1)
            if is_trading_day(date.fromordinal(n))]


class _Client:
    """A slow uptrend with a two-day dip every 24 sessions, staggered by symbol."""

    def get_price_history(self, symbol, *, start, end, as_of, adjustment="raw"):
        offset = 0 if symbol == "SPY" else 2 * SYMBOLS.index(symbol)
        bars, previous = [], None
        for index, day in enumerate(_sessions(min(ORIGIN, start), end)):
            trend = D("15") * (1 + D("0.001") * index)
            phase = (index + offset) % 24
            factor = D("1") if symbol == "SPY" else {0: D("0.97"), 1: D("0.94")}.get(phase, D("1"))
            wobble = D((index * 7 + offset) % 5) / D("2000")
            close = (trend * factor * (1 + wobble)).quantize(D("0.0001"))
            opening = previous if previous is not None else close
            spread = D("0.004") * (1 + offset % 5)
            previous = close
            if day < start:
                continue
            bars.append(PriceBar(
                symbol=symbol, session_date=day, open=opening,
                high=(max(opening, close) * (1 + spread)).quantize(D("0.0001")),
                low=(min(opening, close) * (1 - spread)).quantize(D("0.0001")), close=close, volume=5_000_000,
                adjusted=adjustment != "raw", provider=FIXTURE_PROVIDER,
            ))
        return tuple(bars)


def _write_inputs(directory: Path) -> dict[str, Path]:
    snapshot = directory / "snapshot.json"
    for path, adjustment in ((snapshot, "split"), (price_basis_snapshot_path(snapshot), "raw")):
        assert path is not None
        write_snapshot(path, fetch_snapshot(
            _Client(), symbols=tuple(sorted({*SYMBOLS, "SPY"})), start=IN_SAMPLE[0], end=HOLDOUT_END,
            adjustment=adjustment, as_of=datetime(2024, 3, 28, 23, 59, tzinfo=timezone.utc),
            provider=FIXTURE_PROVIDER,
        ))
    assets = directory / "assets.csv"
    assets.write_text("\n".join([
        "symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at",
        *(f"{s},{s} Corp,NYSE,active,us_equity,True,True,True,True,,2026-11-28T00:00:00+00:00" for s in SYMBOLS),
    ]) + "\n")
    reports = [date(2022, 1, 10)]
    while reports[-1] < date(2024, 8, 1):
        reports.append(date.fromordinal(reports[-1].toordinal() + 91))
    earnings = directory / "earnings.csv"
    earnings.write_text("\n".join([
        "symbol,report_date,source,captured_at",
        *(f"{s},{day},fixture,2026-11-28T00:00:00+00:00" for s in SYMBOLS for day in reports),
    ]) + "\n")
    sectors = directory / "sic.csv"
    sectors.write_text("\n".join([
        "# schema: sec-sic/v1", "symbol,cik,sic,sic_description,captured_at",
        *(f"{s},{i + 1},3571,Computers,2026-11-28T00:00:00+00:00" for i, s in enumerate(SYMBOLS)),
    ]) + "\n")
    return {"snapshot": snapshot, "assets": assets, "earnings": earnings, "sectors": sectors}


def _git(repo, *args):
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True)


def _repo(directory: Path) -> Path:
    """A repository with committed code under src/, standing in for the project's."""
    repo = directory / "repo"
    (repo / "src").mkdir(parents=True)
    (repo / "src" / "code.py").write_text("VALUE = 1\n")
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "user.name", "test")
    _git(repo, "add", "src")
    _git(repo, "commit", "-q", "-m", "code")
    return repo


def _sweep(files, **overrides):
    options = dict(
        in_sample=IN_SAMPLE, data_source="fixture", snapshot_path=files["snapshot"],
        asset_meta_path=files["assets"], earnings_csv_path=files["earnings"], sector_csv_path=files["sectors"],
        random_runs=RANDOM_RUNS, random_seed=7, env={}, now=NOW,
        code_root=files["snapshot"].parent,  # not a repository: no code commit, and never the project's
    )
    options.update(overrides)
    return v2.run_sweep(**options)


def _holdout(files, frozen, repo, report_dir, **overrides):
    options = dict(
        frozen_path=frozen, report_dir=report_dir, data_source="fixture", snapshot_path=files["snapshot"],
        asset_meta_path=files["assets"], earnings_csv_path=files["earnings"], sector_csv_path=files["sectors"],
        trials_path=repo / "trials.jsonl", code_root=repo, env={}, now=NOW,
    )
    options.update(overrides)
    return v2.run_holdout(**options)


@pytest.fixture(scope="module")
def files(tmp_path_factory):
    return _write_inputs(tmp_path_factory.mktemp("v2_inputs"))


@pytest.fixture(scope="module")
def swept(files, tmp_path_factory):
    """One sweep of all twelve variants, from committed code."""
    directory = tmp_path_factory.mktemp("v2_sweep")
    repo = _repo(directory)
    trials = directory / "trials.jsonl"
    summary = _sweep(files, trials_path=trials, code_root=repo)
    return {"summary": summary, "trials": trials, "repo": repo}


def _by_id(summary):
    return {row["variant_id"]: row for row in summary["variants"]}


def _passing(summary, *variant_ids, **changes):
    """The sweep summary with the named variants marked as passing the development gate."""
    forced = copy.deepcopy(summary)
    for row in forced["variants"]:
        row["gate"]["passed"] = row["variant_id"] in variant_ids
    forced.update(changes)
    return forced


def _freeze(swept, repo, *variant_ids, commit=True, edit=None):
    doc = v2.frozen_template(_passing(swept["summary"], *variant_ids, code_commit=_head(repo)))
    assert doc is not None
    if edit:
        edit(doc)
    path = repo / "frozen.json"
    path.write_text(json.dumps(doc), encoding="utf-8")
    if commit:
        _git(repo, "add", "frozen.json")
        _git(repo, "commit", "-q", "-m", "freeze")
    return path


def _head(repo):
    head, _ = v2.code_state(repo)
    return head


TREND = "trend_pullback.atr_none.next_open"
SECTOR = "sector_reversal.atr_none.limit"


# ---- refusals before any run --------------------------------------------------------------------

@pytest.mark.parametrize("window", [
    (date(2017, 12, 29), date(2023, 7, 31)),
    (date(2023, 3, 1), date(2024, 1, 2)),
    (date(2023, 7, 31), date(2023, 3, 1)),
])
def test_an_in_sample_window_outside_2018_to_2023_is_refused(files, tmp_path, window):
    with pytest.raises(Step7Error) as err:
        _sweep(files, in_sample=window, trials_path=tmp_path / "trials.jsonl")
    assert err.value.code == "IN_SAMPLE_WINDOW_INVALID"
    assert not (tmp_path / "trials.jsonl").exists()


def test_an_unregistered_variant_is_refused_before_anything_runs(files, tmp_path):
    with pytest.raises(BacktestError, match="unregistered research variant"):
        _sweep(files, variants=[TREND, "trend_pullback.atr_top10.limit"], trials_path=tmp_path / "trials.jsonl")
    assert not (tmp_path / "trials.jsonl").exists()


def test_a_sector_variant_needs_the_sector_csv(files, tmp_path):
    with pytest.raises(Step7Error, match="sector CSV"):
        _sweep(files, variants=[SECTOR], sector_csv_path=None, trials_path=tmp_path / "trials.jsonl")


def test_a_configuration_that_differs_from_the_registered_parameters_is_refused(files, tmp_path):
    text = DEFAULT_STRATEGY_CONFIG_PATH.read_text()
    edited = tmp_path / "strategies.yaml"
    edited.write_text(text.replace("  rsi2_entry: 10\n", "  rsi2_entry: 12\n", 1))
    assert edited.read_text() != text
    with pytest.raises(Step7Error) as err:
        _sweep(files, variants=[TREND], strategy_config_path=edited, trials_path=tmp_path / "trials.jsonl")
    assert err.value.code == "UNREGISTERED_PARAMETERS" and "rsi2_entry" in str(err.value)


# ---- the sweep ----------------------------------------------------------------------------------

def test_the_sweep_runs_all_twelve_variants_and_appends_one_ledger_line_each(swept):
    summary, trials = swept["summary"], read_trials(swept["trials"])
    assert [row["variant_id"] for row in summary["variants"]] == list(REGISTERED_VARIANTS)
    assert [line["variant_id"] for line in trials] == list(REGISTERED_VARIANTS)
    for line in trials:
        row = _by_id(summary)[line["variant_id"]]
        assert set(line) == set(TRIAL_KEYS) and line["status"] == "complete"
        assert line["run_kind"] == ("diagnostic" if line["variant_id"].startswith("control.") else "in_sample")
        assert line["window"] == ["2023-03-01", "2023-07-31"]
        assert line["config_sha256"] == row["config_sha256"] and line["result_sha256"] == row["result_sha256"]
        assert line["data_sha256"] == summary["bindings"] and set(line["data_sha256"]) == set(v2.BINDING_KEYS)
    assert len({line["config_sha256"] for line in trials}) == 12


def test_each_variant_uses_its_screening_profile_controls_and_diagnostics(swept):
    rows = _by_id(swept["summary"])
    hashes = {}
    for variant_id, row in rows.items():
        spec = REGISTERED_VARIANTS[variant_id]
        hashes.setdefault(spec.screening_profile, set()).add(row["screening_profile_hash"])
        assert row["engine"]["entry_order"] == spec.entry_order
        assert row["engine"]["max_drawdown_fraction"] == "0.10"
        assert row["random_entry"]["runs"] == RANDOM_RUNS
        assert (row["raw_loser"] is not None) == (spec.strategy_id == "sector_reversal")
        assert {"funnel", "excursions", "exposure", "per_year", "concentration", "bootstrap", "gate"} <= set(
            row["diagnostics"])
        assert row["stress_costs"]["backtest_run_id"] != row["metrics"]["backtest_run_id"]
    assert {name: len(found) for name, found in hashes.items()} == {"v1": 1, "v2": 1}
    assert hashes["v1"] != hashes["v2"]


def test_the_synthetic_data_produces_trades_for_both_candidates(swept):
    rows = _by_id(swept["summary"])
    assert rows[TREND]["metrics"]["trades"] > 0 and rows[SECTOR]["metrics"]["trades"] > 0
    funnel = {stage["stage"]: stage["total"] for stage in rows[TREND]["diagnostics"]["funnel"]}
    assert funnel["setup_signal"] > 0 and funnel["filled"] == rows[TREND]["diagnostics"]["limit_fill"]["filled"]


def test_the_widened_earnings_guard_removes_reports_two_sessions_either_side():
    def signal(symbol):
        return SimpleNamespace(symbol=symbol, data_as_of=datetime(2023, 6, 14, 20, tzinfo=timezone.utc))

    # Signal 2023-06-14, five holding days: the guard's window ends 06-23 (06-19 is a holiday). Two
    # sessions wider on each side is 06-12..06-27.
    earnings = {
        "EARLY": (date(2023, 6, 9),), "BEFORE": (date(2023, 6, 12),), "AFTER": (date(2023, 6, 27),),
        "LATE": (date(2023, 6, 28),),
    }
    signals = [signal(s) for s in ("LATE", "BEFORE", "NONE", "AFTER", "EARLY")]
    kept = v2.widened_guard_signals(signals, earnings, 5)
    assert [s.symbol for s in kept] == ["LATE", "NONE", "EARLY"]


def test_every_row_reports_the_widened_guard_run_outside_the_gate(swept):
    for row in swept["summary"]["variants"]:
        wide = row["earnings_guard_sensitivity"]
        assert wide["sessions_each_side"] == 2 and wide["signals_removed"] >= 0
        assert {"trades", "expectancy", "sharpe", "max_drawdown"} <= set(wide)
    assert "widened by 2 sessions" in v2.sweep_markdown(swept["summary"])


def test_the_setup_b_diagnostic_runs_both_entry_orders_in_sample_only(files, tmp_path, capsys):
    args = [
        "setup-b-diagnostic", "--data-source", "fixture", "--snapshot", str(files["snapshot"]), "--asset-csv",
        str(files["assets"]), "--earnings-csv", str(files["earnings"]), "--report-dir", str(tmp_path / "out"),
    ]
    assert v2.main([*args, "--in-sample-start", "2023-03-01", "--in-sample-end", "2023-07-31"], env={}) == 0
    capsys.readouterr()
    report = json.loads((tmp_path / "out" / v2.SETUP_B_JSON_NAME).read_text())
    labels = [f"v1.B_frac0.20_midpoint.{order}" for order in ("limit_at_signal_close", "next_open")]
    assert sorted(report["diagnostics"]) == labels and sorted(report["metrics"]) == labels
    assert all("funnel" in block and "gate" not in block for block in report["diagnostics"].values())
    assert "#### Funnel" in (tmp_path / "out" / v2.SETUP_B_MARKDOWN_NAME).read_text()

    assert v2.main([*args, "--in-sample-start", "2023-03-01", "--in-sample-end", "2024-01-31"], env={}) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "IN_SAMPLE_WINDOW_INVALID"


def test_a_window_without_2021_to_2023_passes_no_variant_and_writes_no_template(swept, tmp_path):
    summary = swept["summary"]
    assert summary["result"] == "no winner" and summary["winners"] == {c: None for c in v2.CANDIDATES}
    assert all("positive_expectancy_years" in row["gate"]["failures"] for row in summary["variants"])
    (tmp_path / v2.TEMPLATE_NAME).write_text("stale")
    paths = v2.write_sweep_outputs(summary, tmp_path)
    assert paths["frozen_template"] is None and not (tmp_path / v2.TEMPLATE_NAME).exists()
    assert json.loads(Path(paths["summary_json"]).read_text())["result"] == "no winner"
    text = Path(paths["summary_markdown"]).read_text()
    assert "No freeze template was produced" in text and all(f"`{v}`" in text for v in REGISTERED_VARIANTS)


def test_a_failed_variant_is_recorded_as_failed_and_the_error_propagates(files, tmp_path, monkeypatch):
    def boom(*args, **kwargs):
        raise BacktestError("boom")

    monkeypatch.setattr(v2, "_sweep_variant", boom)
    with pytest.raises(BacktestError, match="boom"):
        _sweep(files, variants=[TREND], trials_path=tmp_path / "trials.jsonl")
    (line,) = read_trials(tmp_path / "trials.jsonl")
    assert line["status"] == "failed" and line["result_sha256"] is None and line["note"] == "BacktestError"


def test_the_sweep_never_reads_a_bar_after_the_in_sample_end(files, tmp_path, monkeypatch):
    seen = []
    original = v2.screen_universe

    def spy(sessions, bars, meta, **kwargs):
        seen.append(max(bar.session_date for rows in bars.values() for bar in rows))
        seen.append(max(bar.session_date for rows in kwargs["price_bars_by_symbol"].values() for bar in rows))
        return original(sessions, bars, meta, **kwargs)

    monkeypatch.setattr(v2, "screen_universe", spy)
    _sweep(files, variants=[TREND], trials_path=tmp_path / "trials.jsonl")
    assert seen and max(seen) <= IN_SAMPLE[1]


# ---- winners and the template -------------------------------------------------------------------

def _result(variant_id, *, sharpe: str | None = "1.0", trades=150, passed=True):
    return {
        "variant_id": variant_id, "gate": {"passed": passed},
        "metrics": {"sharpe": sharpe, "trades": trades, "expectancy": "1", "backtest_run_id": "r"},
        "config_sha256": "a" * 64, "result_sha256": "b" * 64,
    }


def test_the_winner_is_the_best_sharpe_among_variants_that_pass_the_gate():
    winners = v2.select_winners([
        _result("trend_pullback.atr_top20.limit", sharpe="9.0", passed=False),
        _result("trend_pullback.atr_top20.next_open", sharpe="0.4"),
        _result("trend_pullback.atr_none.limit", sharpe="0.7"),
        _result("trend_pullback.atr_none.next_open", sharpe=None),
        _result("sector_reversal.atr_top20.limit", passed=False),
        _result("control.A_rsi15_sma5.v2profile.limit", sharpe="50"),
    ])
    assert winners["trend_pullback"]["variant_id"] == "trend_pullback.atr_none.limit"
    assert winners["sector_reversal"] is None and set(winners) == set(v2.CANDIDATES)


def test_ties_go_to_more_trades_then_registry_order():
    first, second = "trend_pullback.atr_top20.limit", "trend_pullback.atr_top20.next_open"
    assert v2.select_winners([_result(second), _result(first)])["trend_pullback"]["variant_id"] == first
    more = v2.select_winners([_result(first), _result(second, trades=151)])
    assert more["trend_pullback"]["variant_id"] == second


def test_two_winners_define_one_combined_book(swept):
    doc = v2.frozen_template(_passing(swept["summary"], TREND, SECTOR))
    assert doc is not None and list(doc["variants"]) == ["trend_pullback", "sector_reversal"]
    assert doc["combined_book"]["max_open_positions"] == 6
    assert doc["combined_book"]["candidate_order"] == ["trend_pullback", "sector_reversal"]
    assert doc["combined_book"]["slot_order"] == v2.SLOT_ORDER_RULE
    assert doc["out_of_sample"] == ["2024-01-01", "2024-03-28"] and doc["gate"] == v2.GATE_DOCUMENT
    assert doc["code_commit"] == swept["summary"]["code_commit"] and len(doc["code_commit"]) == 40
    assert {key: doc[key] for key in v2.BINDING_KEYS} == swept["summary"]["bindings"]


def test_one_winner_freezes_one_book_and_no_winner_freezes_nothing(swept):
    one = v2.frozen_template(_passing(swept["summary"], SECTOR))
    assert one is not None and list(one["variants"]) == ["sector_reversal"] and one["combined_book"] is None
    assert v2.frozen_template(_passing(swept["summary"])) is None
    assert v2.frozen_template(_passing(swept["summary"], "control.A_rsi15_sma5.v2profile.limit")) is None


def test_a_partial_sweep_or_uncommitted_code_yields_no_template(swept):
    partial = _passing(swept["summary"], TREND)
    partial["variants"] = [row for row in partial["variants"] if row["variant_id"] != SECTOR]
    assert v2.frozen_template(partial) is None and "partial sweep" in v2.template_refusal(partial)
    dirty = _passing(swept["summary"], TREND, code_commit=None)
    assert v2.frozen_template(dirty) is None and "uncommitted code" in v2.template_refusal(dirty)


def test_code_with_uncommitted_changes_is_not_recorded(tmp_path):
    repo = _repo(tmp_path)
    assert v2.code_state(repo)[1] is True
    (repo / "src" / "code.py").write_text("VALUE = 2\n")
    assert v2.code_state(repo)[1] is False


# ---- freeze and holdout -------------------------------------------------------------------------

def test_the_combined_holdout_runs_once_and_records_the_ledger_and_trials(files, swept, tmp_path):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, TREND, SECTOR)
    loaded = v2.check_freeze(frozen, code_root=repo)
    assert {c: v.variant_id for c, v in loaded.variants.items()} == {
        "trend_pullback": TREND, "sector_reversal": SECTOR}

    outcome = _holdout(files, frozen, repo, tmp_path / "out")
    report = json.loads(Path(outcome["report_json"]).read_text())
    assert report["windows"]["out_of_sample"] == ["2024-01-01", "2024-03-28"]
    assert report["combined_book"]["slot_order"] == v2.SLOT_ORDER_RULE
    assert report["gate"]["verdict"] == outcome["verdict"] == "FAIL"  # far fewer than 100 trades
    assert "min_trades" in report["gate"]["failures"] and report["metrics"]["trades"] > 0
    assert report["diagnostics"]["entry_order"] == "next_open+limit_at_signal_close"
    assert "Combined book" in Path(outcome["report_markdown"]).read_text()

    ledger = json.loads(vs7.ledger_path(frozen).read_text())
    assert ledger["schema"] == "volatile-swing-v2-holdout-ledger/v1"
    assert set(ledger["runs"]) == set(v2.CANDIDATES)
    assert all(entry["status"] == "committed" and entry["verdict"] == "FAIL" for entry in ledger["runs"].values())
    trials = read_trials(repo / "trials.jsonl")
    assert [(t["variant_id"], t["run_kind"], t["status"]) for t in trials] == [
        (TREND, "holdout", "complete"), (SECTOR, "holdout", "complete")]

    with pytest.raises(Step7Error) as err:
        _holdout(files, frozen, repo, tmp_path / "again")
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN" and not (tmp_path / "again").exists()

    # A later freeze that names another variant of a candidate already run is refused too.
    refrozen = _freeze(swept, repo, "trend_pullback.atr_top20.limit")
    with pytest.raises(Step7Error) as err:
        _holdout(files, refrozen, repo, tmp_path / "retune")
    assert err.value.code == "OUT_OF_SAMPLE_ALREADY_RUN" and not (tmp_path / "retune").exists()


def test_a_single_candidate_holdout_uses_its_own_random_control(files, swept, tmp_path):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, SECTOR)
    outcome = _holdout(files, frozen, repo, tmp_path / "out")
    report = json.loads(Path(outcome["report_json"]).read_text())
    assert report["combined_book"] is None and report["variants"] == {"sector_reversal": SECTOR}
    assert report["random_entry"]["setup"] == "A" and report["random_entry"]["seed"] == 7
    assert set(json.loads(vs7.ledger_path(frozen).read_text())["runs"]) == {"sector_reversal"}


def test_an_interrupted_holdout_is_recorded_and_only_the_identical_run_completes_it(
    files, swept, tmp_path, monkeypatch,
):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, TREND)
    original = v2._run_book
    monkeypatch.setattr(v2, "_run_book", lambda *a, **k: (_ for _ in ()).throw(KeyboardInterrupt()))
    with pytest.raises(KeyboardInterrupt):
        _holdout(files, frozen, repo, tmp_path / "out")
    assert read_trials(repo / "trials.jsonl")[-1]["status"] == "abandoned"
    assert json.loads(vs7.ledger_path(frozen).read_text())["runs"]["trend_pullback"]["status"] == "pending"
    monkeypatch.setattr(v2, "_run_book", original)
    _holdout(files, frozen, repo, tmp_path / "out")
    assert json.loads(vs7.ledger_path(frozen).read_text())["runs"]["trend_pullback"]["status"] == "committed"


def _refused(files, frozen, repo, tmp_path, code, **overrides):
    with pytest.raises(Step7Error) as err:
        _holdout(files, frozen, repo, tmp_path / "refused", **overrides)
    assert err.value.code == code
    assert not (tmp_path / "refused").exists() and not vs7.ledger_path(frozen).exists()


def test_an_uncommitted_or_modified_frozen_file_is_refused(files, swept, tmp_path):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, TREND, commit=False)
    _refused(files, frozen, repo, tmp_path, "FROZEN_PARAMETERS_NOT_COMMITTED")
    frozen = _freeze(swept, repo, TREND)
    frozen.write_text(frozen.read_text() + "\n")
    _refused(files, frozen, repo, tmp_path, "FROZEN_PARAMETERS_NOT_COMMITTED")


def test_changed_code_is_refused(files, swept, tmp_path):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, TREND)
    (repo / "src" / "code.py").write_text("VALUE = 2\n")
    _refused(files, frozen, repo, tmp_path, "CODE_NOT_COMMITTED")
    _git(repo, "commit", "-q", "-am", "change")
    _refused(files, frozen, repo, tmp_path, "CODE_CHANGED")


def test_changed_data_or_configuration_is_refused(files, swept, tmp_path):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, TREND)
    changed = tmp_path / "earnings.csv"
    changed.write_text(files["earnings"].read_text() + "AAA,2025-01-15,fixture,2026-11-28T00:00:00+00:00\n")
    _refused(files, frozen, repo, tmp_path, "FROZEN_PARAMETERS_MISMATCH", earnings_csv_path=changed)
    _refused(files, frozen, repo, tmp_path, "FROZEN_PARAMETERS_MISMATCH",
             screening_paths={"v2": v2.SCREENING_PATHS["v1"]})


@pytest.mark.parametrize("edit", [
    lambda doc: doc["gate"]["holdout"].update(min_trades=1),
    lambda doc: doc["variants"]["trend_pullback"].update(entry_order="limit_at_signal_close"),
    lambda doc: doc.update(out_of_sample=["2024-02-01", "2024-03-28"]),
    lambda doc: doc.update(combined_book={"candidate_order": []}),
    lambda doc: doc.update(variants={"trend_pullback": {"variant_id": SECTOR}}),
])
def test_an_edited_frozen_file_is_invalid(swept, tmp_path, edit):
    repo = _repo(tmp_path)
    frozen = _freeze(swept, repo, TREND, edit=edit)
    with pytest.raises(Step7Error) as err:
        v2.load_frozen_parameters(frozen)
    assert err.value.code == "FROZEN_PARAMETERS_INVALID"


def test_the_ledger_is_shared_behind_a_strategy_key(tmp_path):
    with pytest.raises(Step7Error):
        vs7.reserve_oos_run(tmp_path / "f.json", "A", {"run_id": "1"}, strategy_key="other")
    vs7.reserve_oos_run(tmp_path / "f.json", "A", {"run_id": "1"})
    assert json.loads(vs7.ledger_path(tmp_path / "f.json").read_text())["schema"] == vs7.LEDGER_SCHEMA


# ---- command line -------------------------------------------------------------------------------

def test_the_command_line_sweeps_a_subset_and_reports_refusals(files, tmp_path, capsys, monkeypatch):
    original = v2.run_sweep
    monkeypatch.setattr(v2, "run_sweep", lambda **kw: original(random_runs=RANDOM_RUNS, code_root=tmp_path, **kw))
    args = [
        "sweep", "--data-source", "fixture", "--snapshot", str(files["snapshot"]), "--asset-csv",
        str(files["assets"]), "--earnings-csv", str(files["earnings"]), "--trials-path",
        str(tmp_path / "trials.jsonl"), "--report-dir", str(tmp_path / "out"), "--in-sample-start", "2023-03-01",
        "--in-sample-end", "2023-07-31", "--seed", "3",
    ]
    assert v2.main([*args, "--variant", TREND], env={}) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["gates"] == {TREND: "FAIL"} and "partial sweep" in printed["template_refusal"]
    assert (tmp_path / "out" / v2.SUMMARY_JSON_NAME).exists()
    assert len(read_trials(tmp_path / "trials.jsonl")) == 1

    assert v2.main([*args, "--variant", "nope"], env={}) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "BACKTEST_ERROR"
    assert v2.main(["check-freeze", "--frozen-params", str(tmp_path / "absent.json")], env={}) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "FROZEN_PARAMETERS_INVALID"


# ---- the engine's per-signal entry order --------------------------------------------------------

def test_a_signal_s_entry_order_overrides_the_configuration_and_is_hashed_only_when_set():
    sessions = _sessions(date(2023, 1, 3), date(2023, 2, 15))
    bars = tuple(
        HistoricalBar(
            symbol="AAA", session_date=day, open=D("20"), high=D("20.5"), low=D("19.5"), close=D("20"),
            volume=1000, available_at=regular_session_close(day), source_id="t",
        )
        for day in sessions
    )
    provider = FixtureHistoricalDataProvider({"AAA": bars})
    config = BacktestConfiguration(
        start_date=sessions[0], end_date=sessions[-1], symbols=("AAA",), initial_cash=D("100000"),
    )
    signal = EntrySignal(
        signal_id="s", symbol="AAA", generated_after_session=sessions[20], limit_price=D("19"),
        quantity_hint=D("10"),
    )

    def run(entry):
        return run_backtest(configuration=config, data_provider=provider, signals=(entry,))

    limit = run(signal)
    assert [r["reason"] for r in limit.rejected_entries] == ["LIMIT_NOT_FILLED"]
    market = run(replace(signal, entry_order="next_open"))
    assert market.fills[0].side == "BUY" and market.fills[0].fill_price == D("20")
    assert market.backtest_run_id != limit.backtest_run_id
    with pytest.raises(BacktestError):
        replace(signal, entry_order="market")


# ---- the universe screen's price basis (V7 and the v1 "Price basis" contract) -------------------

def _flat_bars(symbol: str, days: list[date], *, close: str, volume: int) -> tuple[HistoricalBar, ...]:
    c = D(close)
    return tuple(
        HistoricalBar(
            symbol=symbol, session_date=day, open=c, high=c * D("1.05"), low=c * D("0.95"), close=c,
            volume=volume, available_at=regular_session_close(day), source_id="t",
        )
        for day in days
    )


def _price_basis_market(adjusted, raw, days: list[date]) -> v2._Market:
    assets = {s: v2.AssetMeta(symbol=s, name=f"{s} Corp Common Stock", exchange="NASDAQ", status="active",
                              asset_class="us_equity") for s in adjusted}
    return v2._Market(
        start=days[-5], end=days[-1], benchmark="SPY", initial_cash=D("100000"), provider=None, bars=adjusted,
        stock_bars=adjusted, price_bars=raw, asset_meta=assets, earnings={}, covered=frozenset(), sectors=None,
        bindings={}, snapshot_hash="h", snapshot_end=days[-1], price_floor_basis="raw",
    )


def test_the_v2_screen_reads_what_each_session_traded_for_the_price_floor_and_dollar_volume():
    days = _sessions(date(2022, 1, 3), date(2023, 1, 31))
    adjusted = {
        "OKAY": _flat_bars("OKAY", days, close="50", volume=1_000_000),
        # A later 1:10 reverse split: traded at $2 (adjusted $20). The floor must read the $2.
        "RVRS": _flat_bars("RVRS", days, close="20", volume=2_000_000),
        # A later 10:1 split: traded at $50 (adjusted $5). The floor must read the $50.
        "FWRD": _flat_bars("FWRD", days, close="5", volume=10_000_000),
        # Adjusted dollar volume clears $25M; what the sessions traded ($5M) does not.
        "THIN": _flat_bars("THIN", days, close="50", volume=1_000_000),
    }
    raw = {
        "OKAY": adjusted["OKAY"],
        "RVRS": _flat_bars("RVRS", days, close="2", volume=20_000_000),
        "FWRD": _flat_bars("FWRD", days, close="50", volume=1_000_000),
        "THIN": _flat_bars("THIN", days, close="50", volume=100_000),
    }
    screen = _price_basis_market(adjusted, raw, days).screen("none")
    assert set(screen) == set(days[-5:])
    for result in screen.values():
        assert set(result.eligible) == {"OKAY", "FWRD"}
        assert result.exclusions == {"RVRS": ("price_below_minimum",), "THIN": ("dollar_volume_below_minimum",)}

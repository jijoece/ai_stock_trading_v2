"""The volatile_swing snapshot fetch requests the consolidated (SIP) feed unless told otherwise."""
from __future__ import annotations

import json
from datetime import date

import pytest

from trading_research.backtesting import strategy_backtest_runner as runner
from trading_research.backtesting import volatile_swing_step7 as step7


class _Snapshot:
    content_hash, symbols, fetch_start, end = "h", ("AAA", "SPY"), date(2017, 2, 21), date(2026, 11, 27)


@pytest.mark.parametrize("extra, feed", [([], "sip"), (["--feed", "iex"], "iex")])
def test_fetch_passes_the_feed_to_the_snapshot(tmp_path, monkeypatch, capsys, extra, feed):
    seen = {}
    monkeypatch.setattr(step7, "load_asset_meta", lambda path: {})
    monkeypatch.setattr(step7, "candidate_symbols", lambda meta: ("AAA",))
    monkeypatch.setattr(step7, "acquire_snapshot", lambda **kw: seen.update(kw) or _Snapshot())
    argv = ["fetch", "--assets-csv", "a.csv", "--snapshot", str(tmp_path / "s.json"), "--freeze-date", "2026-11-27"]
    assert step7.main(argv + extra) == 0
    assert seen["feed"] == feed and json.loads(capsys.readouterr().out)["feed"] == feed


def test_acquire_snapshot_builds_the_client_with_that_feed(tmp_path, monkeypatch):
    seen = {}

    def factory(env, *, feed="iex"):
        seen["feed"] = feed
        raise RuntimeError("stop before any request")

    monkeypatch.setattr(runner, "alpaca_client_from_environment", factory)
    with pytest.raises(RuntimeError, match="stop before any request"):
        runner.acquire_snapshot(
            data_source="alpaca", snapshot_path=tmp_path / "s.json", symbols=("AAA",), start=date(2024, 1, 2),
            end=date(2024, 1, 31), adjustment="split", env={}, now=runner.datetime(2024, 2, 1, tzinfo=runner.timezone.utc),
            feed="sip",
        )
    assert seen["feed"] == "sip"


def test_fetch_writes_the_split_snapshot_and_its_unadjusted_companion(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(step7, "load_asset_meta", lambda path: {})
    monkeypatch.setattr(step7, "candidate_symbols", lambda meta: ("AAA",))
    monkeypatch.setattr(step7, "acquire_snapshot", lambda **kw: calls.append(kw) or _Snapshot())
    target = tmp_path / "s.json"
    argv = ["fetch", "--assets-csv", "a.csv", "--snapshot", str(target), "--freeze-date", "2026-11-27"]
    assert step7.main(argv) == 0
    assert [(c["snapshot_path"], c["adjustment"]) for c in calls] == [
        (target, "split"), (tmp_path / "s.raw.json", "raw"),
    ]
    assert {c["symbols"] for c in calls} == {("AAA", "SPY")} and {c["end"] for c in calls} == {date(2026, 11, 27)}
    out = json.loads(capsys.readouterr().out)
    assert out["price_snapshot"] == str(tmp_path / "s.raw.json") and out["price_snapshot_hash"] == "h"


def test_fetch_refuses_when_the_unadjusted_companion_already_exists(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(step7, "acquire_snapshot", lambda **kw: pytest.fail("must not fetch"))
    (tmp_path / "s.raw.json").write_text("{}")
    argv = ["fetch", "--assets-csv", "a.csv", "--snapshot", str(tmp_path / "s.json"), "--freeze-date", "2026-11-27"]
    assert step7.main(argv) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "SNAPSHOT_EXISTS"
    assert not (tmp_path / "s.json").exists()


def test_fetch_raw_snapshot_overrides_where_the_unadjusted_snapshot_goes(tmp_path, monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(step7, "load_asset_meta", lambda path: {})
    monkeypatch.setattr(step7, "candidate_symbols", lambda meta: ("AAA",))
    monkeypatch.setattr(step7, "acquire_snapshot", lambda **kw: calls.append(kw) or _Snapshot())
    target, raw = tmp_path / "s.json", tmp_path / "elsewhere.json"
    argv = ["fetch", "--assets-csv", "a.csv", "--snapshot", str(target), "--freeze-date", "2026-11-27"]
    assert step7.main(argv + ["--raw-snapshot", str(raw)]) == 0
    assert [(c["snapshot_path"], c["adjustment"]) for c in calls] == [(target, "split"), (raw, "raw")]
    assert json.loads(capsys.readouterr().out)["price_snapshot"] == str(raw)
    assert step7.main(argv + ["--raw-snapshot", str(target)]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "INVALID_ARGUMENT" and len(calls) == 2


class _Stop(Exception):
    pass


def test_the_report_reads_the_unadjusted_companion_for_the_universe_screen(tmp_path, monkeypatch):
    from decimal import Decimal

    from trading_research.backtesting import volatile_swing_report as report

    calls = []

    def capture(**kwargs):
        calls.append((kwargs["snapshot_path"], kwargs["adjustment"]))
        if len(calls) == 2:
            raise _Stop
        return _Snapshot()

    monkeypatch.setattr(report, "load_asset_meta", lambda path: {})
    monkeypatch.setattr(report, "acquire_snapshot", capture)
    with pytest.raises(_Stop):
        report.run_volatile_swing_report(
            strategy_config_path=None, symbols=("AAA",), in_sample=(date(2024, 1, 2), date(2024, 6, 28)),
            out_of_sample=(date(2024, 7, 1), date(2024, 12, 31)), initial_cash=Decimal("100000"),
            data_source="alpaca", snapshot_path=tmp_path / "s.json", asset_meta_path=tmp_path / "a.csv",
            earnings_csv_path=tmp_path / "e.csv",
        )
    assert calls == [(tmp_path / "s.json", "split"), (tmp_path / "s.raw.json", "raw")]

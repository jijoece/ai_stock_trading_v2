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

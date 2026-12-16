from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from trading_research.backtesting.models import BacktestError
from trading_research.backtesting.research_trials import (
    DEFAULT_TRIALS_PATH,
    REGISTERED_VARIANTS,
    append_trial,
    read_trials,
    require_registered,
)

EXPECTED_IDS = {
    f"{strategy}.atr_{screen}.{order}"
    for strategy in ("trend_pullback", "sector_reversal")
    for screen in ("top20", "none")
    for order in ("limit", "next_open")
} | {
    f"control.A_rsi15_sma5.{profile}profile.{order}"
    for profile in ("v1", "v2")
    for order in ("limit", "next_open")
}


def _entry(**overrides: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "variant_id": "trend_pullback.atr_top20.limit",
        "run_kind": "in_sample",
        "window": ["2018-01-01", "2023-12-31"],
        "config_sha256": "a" * 64,
        "data_sha256": {"bars": "b" * 64},
        "result_sha256": "c" * 64,
        "recorded_at": "2026-12-13T10:00:00+00:00",
        "status": "complete",
        "note": "",
    }
    entry.update(overrides)
    return entry


def test_registered_set_is_exactly_the_twelve_pre_registered_variants() -> None:
    assert len(EXPECTED_IDS) == 12
    assert set(REGISTERED_VARIANTS) == EXPECTED_IDS
    for variant_id, spec in REGISTERED_VARIANTS.items():
        assert spec.entry_order == ("next_open" if variant_id.endswith(".next_open") else "limit_at_signal_close")
        if variant_id.startswith("control."):
            assert spec.strategy_id == "volatile_swing"
            assert spec.atr_screen == "top20"
            assert spec.screening_profile == ("v1" if ".v1profile." in variant_id else "v2")
            assert dict(spec.parameters) == {"setup": "A", "rsi2_entry": "15", "exit_sma": "5"}
        else:
            assert variant_id.startswith(f"{spec.strategy_id}.atr_{spec.atr_screen}.")
            assert spec.screening_profile == "v2"


def test_candidate_parameters() -> None:
    assert dict(require_registered("trend_pullback.atr_none.next_open").parameters) == {
        "rsi2_entry": "10", "trend_sma": "200", "fast_sma": "50", "exit_sma": "5",
    }
    assert dict(require_registered("sector_reversal.atr_top20.limit").parameters) == {
        "lookback": "5", "min_peers": "10", "bottom_fraction": "0.10", "trend_sma": "200",
    }


def test_registry_is_immutable() -> None:
    spec = require_registered("trend_pullback.atr_top20.limit")
    with pytest.raises(TypeError):
        REGISTERED_VARIANTS["extra"] = spec  # type: ignore[index]
    with pytest.raises(TypeError):
        spec.parameters["rsi2_entry"] = "20"  # type: ignore[index]


def test_unknown_variant_is_refused(tmp_path: Path) -> None:
    with pytest.raises(BacktestError, match="unregistered"):
        require_registered("trend_pullback.atr_top10.limit")
    path = tmp_path / "trials.jsonl"
    with pytest.raises(BacktestError, match="unregistered"):
        append_trial(path, _entry(variant_id="c3.range_reclaim"))
    assert not path.exists()


def test_round_trip_preserves_order_and_creates_parents(tmp_path: Path) -> None:
    path = tmp_path / "nested" / "trials.jsonl"
    assert read_trials(path) == ()
    first = _entry()
    second = _entry(
        variant_id="control.A_rsi15_sma5.v1profile.limit", run_kind="diagnostic", status="failed",
        data_sha256={}, result_sha256=None, note="data load failed\nsecond line",
    )
    append_trial(path, first)
    append_trial(path, second)
    assert read_trials(path) == (first, second)
    assert path.read_bytes().count(b"\n") == 2


def test_append_preserves_existing_bytes(tmp_path: Path) -> None:
    path = tmp_path / "trials.jsonl"
    original = b'{"hand":  "written",   "earlier": 1}\n'
    path.write_bytes(original)
    append_trial(path, _entry())
    assert path.read_bytes().startswith(original)
    assert len(read_trials(path)) == 2


def test_valid_tail_without_newline_is_not_merged_into(tmp_path: Path) -> None:
    path = tmp_path / "trials.jsonl"
    path.write_bytes(b'{"earlier": 1}')
    append_trial(path, _entry())
    assert path.read_bytes().startswith(b'{"earlier": 1}\n')
    assert len(read_trials(path)) == 2


@pytest.mark.parametrize("tail", [b'{"variant_id": "trend', b'{"ok": 1}\nnot json\n', b'{"ok": 1}\n\n', b"[1]\n"])
def test_malformed_tail_is_refused_and_left_untouched(tmp_path: Path, tail: bytes) -> None:
    path = tmp_path / "trials.jsonl"
    path.write_bytes(tail)
    with pytest.raises(BacktestError, match="trial ledger"):
        append_trial(path, _entry())
    assert path.read_bytes() == tail
    with pytest.raises(BacktestError, match="trial ledger"):
        read_trials(path)


@pytest.mark.parametrize(
    "overrides",
    [
        {"run_kind": "oos"},
        {"status": "done"},
        {"window": ["2023-12-31", "2018-01-01"]},
        {"window": ["2018-01-01"]},
        {"config_sha256": "abc"},
        {"data_sha256": {}},
        {"data_sha256": {"bars": "xyz"}},
        {"result_sha256": None},
        {"recorded_at": "2026-12-13T10:00:00"},
        {"recorded_at": "2026-12-13T10:00:00-05:00"},
        {"note": None},
        {"extra": 1},
    ],
)
def test_invalid_entries_are_refused(tmp_path: Path, overrides: dict[str, Any]) -> None:
    path = tmp_path / "trials.jsonl"
    with pytest.raises(BacktestError):
        append_trial(path, _entry(**overrides))
    assert not path.exists()


def test_missing_key_is_refused(tmp_path: Path) -> None:
    entry = _entry()
    del entry["note"]
    with pytest.raises(BacktestError, match="missing"):
        append_trial(tmp_path / "trials.jsonl", entry)


def test_default_path() -> None:
    assert DEFAULT_TRIALS_PATH == Path("data/research/volatile-swing-v2-trials.jsonl")

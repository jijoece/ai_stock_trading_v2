"""Volatile-swing v2 screening profile (plan V9): null disables only the price and volatility caps."""
from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import pstdev

import pytest
import yaml

from tests.unit._backtest_history_helpers import session_dates
from tests.unit.test_screener import NOW, good_candidate
from trading_research.analysis.screener import (
    DEFAULT_SCREENING_CONFIG_PATH,
    ScreeningConfigError,
    load_screening_config,
    screen_candidate,
)
from trading_research.backtesting.models import HistoricalBar
from trading_research.backtesting.screening_profile import (
    EVALUATED_GATES,
    backtest_screening_result,
    describe_profile,
    profile_hash,
)
from trading_research.evaluation.market_calendar import regular_session_close

V2_PATH = DEFAULT_SCREENING_CONFIG_PATH.with_name("screening.volatile_swing_v2.yaml")
CAPS = {"max_share_price", "max_realized_volatility"}
V1 = load_screening_config()
V2 = load_screening_config(V2_PATH)
# The v1 profile's hash computed with the code from before null was supported (revision 97113d3). v1 runs
# are identified by it, so a change to config/screening.yaml or to the description must be deliberate.
V1_PROFILE_HASH = "c7416d8020cc360ed4d3eff77b449f75e55b8aadd6e3d2f2b78832a085fa9943"


def _bars(closes: list[float]) -> tuple[HistoricalBar, ...]:
    days = session_dates(date(2023, 1, 3), len(closes))
    return tuple(
        HistoricalBar(
            symbol="AAA", session_date=day, open=Decimal(str(c)), high=Decimal(str(c)), low=Decimal(str(c)),
            close=Decimal(str(c)), volume=1_000_000, available_at=regular_session_close(day), source_id="test",
        )
        for day, c in zip(days, closes)
    )


def test_v2_file_differs_from_v1_only_in_the_two_caps():
    v1, v2 = (yaml.safe_load(Path(p).read_text()) for p in (DEFAULT_SCREENING_CONFIG_PATH, V2_PATH))
    assert set(v1) == set(v2)
    assert {key for key in v1 if v1[key] != v2[key]} == CAPS
    assert all(v2[key] is None for key in CAPS)
    assert V2.max_share_price is None and V2.max_realized_volatility is None
    assert V1.max_share_price == 25.0 and V1.max_realized_volatility == 0.08


def test_a_40_dollar_stock_with_10_percent_volatility_passes_v2_and_fails_v1():
    # Returns alternate +10% / -10% and the latest close is $40; built backwards from it.
    closes = [40.0]
    for i in range(29):
        closes.insert(0, closes[0] / (1.1 if i % 2 == 0 else 0.9))
    returns = [closes[i] / closes[i - 1] - 1 for i in range(len(closes) - 20, len(closes))]
    assert pstdev(returns) == pytest.approx(0.10, abs=0.001) and closes[-1] == 40.0
    bars = _bars(closes)
    now = bars[-1].available_at

    v1 = backtest_screening_result("AAA", bars, config=V1, now=now)
    v2 = backtest_screening_result("AAA", bars, config=V2, now=now)

    assert {g.gate for g in v1.gate_results if not g.passed} == CAPS
    assert v2.passed and not v1.passed
    assert {g.gate for g in v2.gate_results} == set(EVALUATED_GATES) - CAPS


def test_disabled_gates_are_recorded_and_change_the_profile_hash():
    described = describe_profile(V2)
    assert described["disabled"] == [{"gate": g, "status": "disabled"} for g in EVALUATED_GATES if g in CAPS]
    assert not CAPS & {row["gate"] for row in described["evaluated"]}
    assert profile_hash(V2) != profile_hash(V1)


def test_v1_profile_description_and_hash_are_unchanged():
    described = describe_profile(V1)
    assert set(described) == {"profile", "source_config_hash", "source_config_version", "evaluated", "not_evaluated"}
    assert [row["gate"] for row in described["evaluated"]] == list(EVALUATED_GATES)
    assert [row["threshold"] for row in described["evaluated"]] == [25.0, 2000000.0, 0.08, 900.0]
    assert profile_hash(V1) == V1_PROFILE_HASH


def test_a_missing_key_is_still_an_error_and_null_elsewhere_is_refused(tmp_path):
    raw = yaml.safe_load(DEFAULT_SCREENING_CONFIG_PATH.read_text())
    target = tmp_path / "s.yaml"
    for cap in CAPS:
        target.write_text(yaml.safe_dump({k: v for k, v in raw.items() if k != cap}))
        with pytest.raises(ScreeningConfigError, match=cap):
            load_screening_config(target)
    for key in ("max_bid_ask_spread_bps", "exclude_otc", "version"):
        target.write_text(yaml.safe_dump({**raw, key: None}))
        with pytest.raises(ScreeningConfigError, match=key):
            load_screening_config(target)


def test_the_production_screener_skips_a_disabled_gate_too():
    candidate = good_candidate()
    candidate = replace(candidate, market=replace(candidate.market, price=Decimal("40"), realized_volatility=0.10))

    v1 = screen_candidate(candidate, V1, NOW)
    v2 = screen_candidate(candidate, V2, NOW)

    assert {g.gate for g in v1.gate_results if not g.passed} == CAPS
    assert v2.passed
    assert {g.gate for g in v2.gate_results} == {g.gate for g in v1.gate_results} - CAPS

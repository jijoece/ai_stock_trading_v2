"""volatile_swing config block and operating controls (docs/volatile-swing-plan.md Steps 2 and 6).

Offline: reads the tracked config/strategies.yaml and temp copies of it only.
"""
from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

from trading_research.backtesting.strategy_backtest_runner import SUPPORTED_STRATEGIES
from trading_research.paper_books import strategy_bridge
from trading_research.strategies.config import (
    DEFAULT_STRATEGY_CONFIG_PATH,
    StrategyConfigError,
    VolatileSwingConfig,
    load_strategy_config,
    load_volatile_swing_config,
)
from trading_research.strategies.controls import (
    BACKTEST_ONLY_STRATEGY_IDS,
    KNOWN_STRATEGY_IDS,
    PAPER_CAPABLE_RESEARCH_IDS,
    STRATEGY_MODE_BACKTEST,
    StrategyControls,
)

SECTION = "volatile_swing"
SRC = Path(__file__).resolve().parents[2] / "src" / "trading_research"
_MODE_ENTRY = "  volatile_swing:\n    mode: backtest"
_BLOCK_START = "\n# Volatile-stock swing mean-reversion research strategy"


def _text() -> str:
    return DEFAULT_STRATEGY_CONFIG_PATH.read_text()


def _write(tmp_path, text: str) -> Path:
    path = tmp_path / "strategies.yaml"
    path.write_text(text)
    return path


def _without_block(text: str) -> str:
    """The `volatile_swing:` block is the last section of the file."""
    assert text.index(_BLOCK_START) > text.index("\nearnings_gap_intraday:")
    return text[: text.index(_BLOCK_START)] + "\n"


def test_shipped_config_loads_the_plan_values():
    cfg = load_volatile_swing_config()
    assert load_strategy_config().volatile_swing == cfg
    assert cfg.enabled is True and cfg.enabled_setups == ("A", "B")
    assert (cfg.setup_a_rsi2_entry, cfg.setup_a_exit_sma_days) == (Decimal("15"), 5)  # A_rsi15_sma5
    assert (cfg.setup_b_range_entry_fraction, cfg.setup_b_range_exit) == (Decimal("0.20"), "midpoint")
    assert (cfg.atr_period, cfg.atr_stop_multiple, cfg.maximum_holding_days) == (14, Decimal("3"), 5)
    assert (cfg.max_open_positions, cfg.risk_fraction, cfg.max_symbol_equity_fraction) == (6, Decimal("0.0075"), Decimal("0.10"))
    assert (cfg.slippage_bps, cfg.stop_slippage_multiplier) == (Decimal("10"), Decimal("2"))
    assert cfg.configuration_hash


def test_numbers_parse_as_decimal_text_not_float():
    cfg = load_volatile_swing_config()
    assert str(cfg.risk_fraction) == "0.0075" and isinstance(cfg.slippage_bps, Decimal)


def test_global_activation_stage_is_unchanged_and_selection_disabled():
    config = load_strategy_config()
    assert config.activation_stage == "STAGE_2_HISTORICAL_BACKTEST"
    assert config.strategy_candidate_selection_enabled is False


def test_existing_strategy_hashes_and_controls_are_unchanged_by_the_new_block(tmp_path):
    with_block = load_strategy_config()
    without = load_strategy_config(_write(tmp_path, _without_block(_text()).replace(_MODE_ENTRY, "")))
    for name in ("momentum_breakout", "mean_reversion", "event_catalyst", "shortlist"):
        assert getattr(with_block, name) == getattr(without, name)
    assert with_block.controls == without.controls
    assert without.volatile_swing is None and with_block.volatile_swing is not None


def test_strategy_config_loads_when_the_section_is_absent(tmp_path):
    path = _write(tmp_path, _without_block(_text()))
    assert load_strategy_config(path).volatile_swing is None
    with pytest.raises(StrategyConfigError, match="no volatile_swing section"):
        load_volatile_swing_config(path)


def test_shipped_config_keeps_volatile_swing_at_backtest():
    config = load_strategy_config()
    assert config.research_controls_for(SECTION) == StrategyControls(
        strategy_id=SECTION, mode=STRATEGY_MODE_BACKTEST, activation_stage=config.activation_stage,
    )


def test_volatile_swing_is_paper_capable_but_never_a_default_paper_strategy():
    assert PAPER_CAPABLE_RESEARCH_IDS == (SECTION,)
    assert SECTION not in KNOWN_STRATEGY_IDS and SECTION not in BACKTEST_ONLY_STRATEGY_IDS
    assert BACKTEST_ONLY_STRATEGY_IDS == ("earnings_gap_intraday", "trend_pullback", "sector_reversal")
    assert KNOWN_STRATEGY_IDS == ("momentum_breakout", "mean_reversion", "event_catalyst")
    config = load_strategy_config()
    # `controls` is what the existing paper bridge / paper cycle consume
    assert set(config.controls) == set(KNOWN_STRATEGY_IDS)
    assert set(config.research_controls) == set(PAPER_CAPABLE_RESEARCH_IDS)
    assert SECTION not in config.backtest_only_controls
    with pytest.raises(StrategyConfigError):
        config.controls_for(SECTION)
    with pytest.raises(StrategyConfigError):
        config.research_controls_for("mean_reversion")
    assert SECTION not in SUPPORTED_STRATEGIES


def _with_entry(entry: str, *, global_stage: str = "STAGE_2_HISTORICAL_BACKTEST") -> str:
    """The shipped file with the volatile_swing controls entry replaced and the global stage set."""
    text = _text()
    assert _MODE_ENTRY in text
    text = text.replace(_MODE_ENTRY, entry, 1)
    return text.replace("activation_stage: STAGE_2_HISTORICAL_BACKTEST", f"activation_stage: {global_stage}", 1)


def _both_loaders_refuse(path: Path, match: str) -> None:
    with pytest.raises(StrategyConfigError, match=match):
        load_strategy_config(path)
    with pytest.raises(StrategyConfigError, match=match):
        load_volatile_swing_config(path)


@pytest.mark.parametrize("global_stage", ["STAGE_2_HISTORICAL_BACKTEST", "STAGE_5_LOCAL_PAPER_BOOK"])
@pytest.mark.parametrize("mode", ["backtest", "shadow", "paper"])
def test_loaders_accept_backtest_shadow_and_paper(tmp_path, mode, global_stage):
    path = _write(tmp_path, _with_entry(f"  volatile_swing:\n    mode: {mode}", global_stage=global_stage))
    config = load_strategy_config(path)
    controls = config.research_controls_for(SECTION)
    assert (controls.mode, controls.activation_stage) == (mode, global_stage)
    assert set(config.controls) == set(KNOWN_STRATEGY_IDS)  # never joins the default-paper mapping
    assert load_volatile_swing_config(path) == config.volatile_swing
    # the mode is an operating control, not a scanner setting
    assert config.volatile_swing == load_strategy_config().volatile_swing


def test_loaders_refuse_live(tmp_path):
    path = _write(tmp_path, _with_entry("  volatile_swing:\n    mode: live", global_stage="STAGE_7_MULTI_DAY_PAPER_SOAK"))
    _both_loaders_refuse(path, "ADR 0010")


@pytest.mark.parametrize("mode", ["Paper", "bogus", "null_string", "null", "true"])
def test_loaders_refuse_unknown_modes(tmp_path, mode):
    _both_loaders_refuse(_write(tmp_path, _with_entry(f"  volatile_swing:\n    mode: {mode}")), "mode")


@pytest.mark.parametrize("entry", [
    "", "  volatile_swing:", "  volatile_swing: {}", "  volatile_swing:\n    signal_validity_sessions: 2",
])
def test_a_missing_entry_or_mode_means_backtest_even_at_a_paper_stage(tmp_path, entry):
    path = _write(tmp_path, _with_entry(entry, global_stage="STAGE_5_LOCAL_PAPER_BOOK"))
    config = load_strategy_config(path)
    assert config.research_controls_for(SECTION).mode == STRATEGY_MODE_BACKTEST
    assert SECTION not in config.controls
    load_volatile_swing_config(path)


def test_a_missing_controls_section_means_backtest(tmp_path):
    text = _text()
    start, end = text.index("\nstrategy_controls:\n"), text.index("\nmomentum_breakout:\n")
    config = load_strategy_config(_write(tmp_path, text[:start] + text[end:]))
    assert config.research_controls_for(SECTION).mode == STRATEGY_MODE_BACKTEST
    assert config.controls_for("mean_reversion").mode == "paper"  # existing default is unchanged


@pytest.mark.parametrize("global_stage, stage", [
    ("STAGE_2_HISTORICAL_BACKTEST", "STAGE_5_LOCAL_PAPER_BOOK"),
    ("STAGE_5_LOCAL_PAPER_BOOK", "STAGE_6_SUPERVISED_ALPACA_PAPER"),
])
def test_a_stage_past_the_global_stage_is_refused(tmp_path, global_stage, stage):
    entry = f"  volatile_swing:\n    mode: paper\n    activation_stage: {stage}"
    _both_loaders_refuse(_write(tmp_path, _with_entry(entry, global_stage=global_stage)), "ceiling")


def test_an_unknown_stage_is_refused(tmp_path):
    entry = "  volatile_swing:\n    mode: paper\n    activation_stage: STAGE_9"
    _both_loaders_refuse(_write(tmp_path, _with_entry(entry)), "not a known stage")


def test_controls_entry_takes_the_same_settings_as_other_strategies(tmp_path):
    entry = (
        "  volatile_swing:\n    mode: shadow\n    activation_stage: STAGE_4_SHADOW_RECOMMENDATION_TRACKING\n"
        "    symbol_allowlist: [AAA, BBB]\n    capital_budget_usd: \"25000\"\n"
        "    risk_budget_fraction: \"0.045\"\n    signal_validity_sessions: 2"
    )
    path = _write(tmp_path, _with_entry(entry, global_stage="STAGE_5_LOCAL_PAPER_BOOK"))
    assert load_strategy_config(path).research_controls_for(SECTION) == StrategyControls(
        strategy_id=SECTION, mode="shadow", activation_stage="STAGE_4_SHADOW_RECOMMENDATION_TRACKING",
        symbol_allowlist=("AAA", "BBB"), capital_budget_usd=Decimal("25000"),
        risk_budget_fraction=Decimal("0.045"), signal_validity_sessions=2,
    )


@pytest.mark.parametrize("entry, match", [
    ("  volatile_swing:\n    surprise: 1", "unknown keys"),
    ("  volatile_swing: false", "must be a mapping"),
    ("  volatile_swing: []", "must be a mapping"),
    ("  volatile_swing:\n    capital_budget_usd: 0", "capital_budget_usd"),
    ("  volatile_swing:\n    signal_validity_sessions: 0", "signal_validity_sessions"),
    ("  volatile_swing:\n    symbol_allowlist: false", "symbol_allowlist"),
])
def test_invalid_controls_entries_fail_closed(tmp_path, entry, match):
    _both_loaders_refuse(_write(tmp_path, _with_entry(entry)), match)


def test_paper_bridge_has_no_default_paper_controls_for_volatile_swing(tmp_path):
    entry = "  volatile_swing:\n    mode: paper"
    config = load_strategy_config(_write(tmp_path, _with_entry(entry, global_stage="STAGE_5_LOCAL_PAPER_BOOK")))
    # no mapping at all, or the mapping the existing paper cycle passes: not enabled either way
    assert strategy_bridge._controls_for(None, SECTION) is None
    assert strategy_bridge._controls_for(config.controls, SECTION) is None
    assert strategy_bridge._controls_for(config.research_controls, SECTION) == config.research_controls_for(SECTION)
    # the existing no-mapping default is unchanged for every other id
    for strategy_id in KNOWN_STRATEGY_IDS:
        default = strategy_bridge._controls_for(None, strategy_id)
        assert default is not None and default.mode == "paper"


def test_unknown_section_key_is_rejected(tmp_path):
    text = _text().replace("  enabled_setups: [A, B]", "  enabled_setups: [A, B]\n  rsi_period: 2", 1)
    path = _write(tmp_path, text)
    with pytest.raises(StrategyConfigError, match="unknown keys"):
        load_strategy_config(path)
    with pytest.raises(StrategyConfigError, match="unknown keys"):
        load_volatile_swing_config(path)


@pytest.mark.parametrize("key", [
    "enabled", "setup_a_rsi2_entry", "setup_a_exit_sma_days", "setup_b_range_entry_fraction", "setup_b_range_exit",
])
def test_every_tuning_key_is_required(tmp_path, key):
    text = _text()
    start, end = text.index("\nvolatile_swing:\n"), len(text)
    block = "\n".join(line for line in text[start:end].split("\n") if not line.startswith(f"  {key}:"))
    assert block != text[start:end]
    with pytest.raises(StrategyConfigError, match="missing keys"):
        load_strategy_config(_write(tmp_path, text[:start] + block + text[end:]))


@pytest.mark.parametrize("old, new, match", [
    ("  setup_a_rsi2_entry: 15", "  setup_a_rsi2_entry: abc", "must be a number"),
    ("  setup_a_rsi2_entry: 15", "  setup_a_rsi2_entry: true", "must be a number"),
    ("  setup_a_exit_sma_days: 5", "  setup_a_exit_sma_days: 5.5", "must be an integer"),
    ("  enabled: true\n  setup_a_rsi2_entry", "  enabled: yes_please\n  setup_a_rsi2_entry", "true or false"),
    ("  setup_b_range_exit: midpoint", "  setup_b_range_exit: bottom", "setup_b_range_exit"),
    ("  setup_b_range_exit: midpoint", "  setup_b_range_exit: 1", "must be a string"),
    ("  risk_fraction: 0.0075", "  risk_fraction: 0", "risk_fraction"),
    ("  slippage_bps: 10", "  slippage_bps: -1", "slippage_bps"),
    ("  stop_slippage_multiplier: 2", "  stop_slippage_multiplier: 0.5", "stop_slippage_multiplier"),
    ("  enabled_setups: [A, B]", "  enabled_setups: [A, C]", "enabled_setups"),
    ("  enabled_setups: [A, B]", "  enabled_setups: A", "list of setup ids"),
    ("  enabled_setups: [A, B]", "  enabled_setups: []", "enabled_setups"),
])
def test_invalid_values_are_rejected(tmp_path, old, new, match):
    text = _text().replace(old, new, 1)
    assert text != _text()
    with pytest.raises(StrategyConfigError, match=match):
        load_strategy_config(_write(tmp_path, text))


def test_non_mapping_section_is_rejected(tmp_path):
    text = _without_block(_text()) + "volatile_swing: [1, 2]\n"
    with pytest.raises(StrategyConfigError, match="must be a mapping"):
        load_strategy_config(_write(tmp_path, text))


def test_duplicate_yaml_keys_are_rejected(tmp_path):
    text = _text().replace("  risk_fraction: 0.0075", "  risk_fraction: 0.01\n  risk_fraction: 0.0075", 1)
    with pytest.raises(StrategyConfigError, match="duplicate mapping key"):
        load_strategy_config(_write(tmp_path, text))


def test_a_single_setup_configuration_loads(tmp_path):
    text = _text().replace("  enabled_setups: [A, B]", "  enabled_setups: [B]", 1)
    assert load_strategy_config(_write(tmp_path, text)).volatile_swing.enabled_setups == ("B",)


def test_config_is_a_frozen_dataclass():
    cfg = load_volatile_swing_config()
    assert isinstance(cfg, VolatileSwingConfig)
    with pytest.raises(AttributeError):
        cfg.risk_fraction = Decimal("1")  # type: ignore[misc]


# ---- the selector and paper bridge never see volatile_swing ------------------------------------

@pytest.mark.parametrize("relative", [
    "strategies/selector.py", "paper_books/strategy_bridge.py", "backtesting/strategy_backtest_runner.py",
])
def test_selector_paper_bridge_and_runner_never_reference_volatile_swing(relative):
    assert "volatile_swing" not in (SRC / relative).read_text()


def test_only_the_scanner_config_report_candidates_and_paper_cycle_modules_import_volatile_swing():
    # volatile_swing_report.py (Step 4) is the backtest runner entry; forward_testing/volatile_swing_candidates.py
    # (Step 6A.2) is the daily candidate list and volatile_swing_paper_cycle.py (Step 6A.3) its dedicated paper
    # cycle. The v2 research modules reuse its earnings guard: strategies/trend_pullback.py and
    # strategies/sector_reversal.py (both backtest-only), and its reason codes in
    # backtesting/research_diagnostics.py. They are the only importers besides the scanner and config modules,
    # and none is imported by the selector, paper bridge or generic runner (checked above).
    importers = []
    for path in SRC.rglob("*.py"):
        if path.name in {"volatile_swing.py", "config.py", "volatile_swing_report.py"}:
            continue
        for node in ast.walk(ast.parse(path.read_text())):
            names = []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or ""] + [alias.name for alias in node.names]
            elif isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            if any(name.endswith("volatile_swing") for name in names):
                importers.append(path.relative_to(SRC).as_posix())
    assert sorted(set(importers)) == [
        "backtesting/research_diagnostics.py",
        "forward_testing/volatile_swing_candidates.py", "forward_testing/volatile_swing_paper_cycle.py",
        "strategies/sector_reversal.py", "strategies/trend_pullback.py",
    ]

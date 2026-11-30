"""volatile_swing config block and backtest-only controls (docs/volatile-swing-plan.md Step 2).

Offline: reads the tracked config/strategies.yaml and temp copies of it only.
"""
from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

from trading_research.backtesting.strategy_backtest_runner import SUPPORTED_STRATEGIES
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
    STRATEGY_MODE_BACKTEST,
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
    assert (cfg.setup_a_rsi2_entry, cfg.setup_a_exit_sma_days) == (Decimal("10"), 5)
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


def test_volatile_swing_is_backtest_only_and_never_a_paper_strategy():
    assert SECTION in BACKTEST_ONLY_STRATEGY_IDS and SECTION not in KNOWN_STRATEGY_IDS
    config = load_strategy_config()
    assert SECTION not in config.controls
    assert config.backtest_only_controls[SECTION].mode == STRATEGY_MODE_BACKTEST
    assert set(config.controls) == set(KNOWN_STRATEGY_IDS)
    assert SECTION not in SUPPORTED_STRATEGIES


@pytest.mark.parametrize("mode", ["paper", "shadow", "live", "Paper", "bogus", "null_string"])
def test_loader_refuses_every_mode_but_backtest(tmp_path, mode):
    text = _text().replace(_MODE_ENTRY, f"  volatile_swing:\n    mode: {mode}", 1)
    assert f"mode: {mode}" in text
    path = _write(tmp_path, text)
    with pytest.raises(StrategyConfigError, match="research-only"):
        load_strategy_config(path)
    with pytest.raises(StrategyConfigError, match="research-only"):
        load_volatile_swing_config(path)


def test_loader_refuses_paper_mode_even_with_a_paper_stage(tmp_path):
    text = _text().replace("activation_stage: STAGE_2_HISTORICAL_BACKTEST", "activation_stage: STAGE_5_LOCAL_PAPER_BOOK", 1)
    text = text.replace(_MODE_ENTRY, "  volatile_swing:\n    mode: paper", 1)
    with pytest.raises(StrategyConfigError):
        load_strategy_config(_write(tmp_path, text))


def test_mode_defaults_to_backtest_when_the_entry_is_absent(tmp_path):
    config = load_strategy_config(_write(tmp_path, _text().replace(_MODE_ENTRY + "\n", "", 1)))
    assert config.backtest_only_controls[SECTION].mode == "backtest"


def test_controls_entry_takes_only_mode(tmp_path):
    text = _text().replace(_MODE_ENTRY, _MODE_ENTRY + "\n    symbol_allowlist: [AAA]", 1)
    with pytest.raises(StrategyConfigError, match="unknown keys"):
        load_strategy_config(_write(tmp_path, text))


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
    ("  setup_a_rsi2_entry: 10", "  setup_a_rsi2_entry: abc", "must be a number"),
    ("  setup_a_rsi2_entry: 10", "  setup_a_rsi2_entry: true", "must be a number"),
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


def test_only_the_scanner_config_and_backtest_report_modules_import_volatile_swing():
    # volatile_swing_report.py (Step 4) is the backtest-only runner entry; it is the one other importer
    # and is itself never imported by the selector, paper bridge or generic runner (checked above).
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
    assert importers == []

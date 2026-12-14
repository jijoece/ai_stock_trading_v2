"""Load and validate config/strategies.yaml (Milestone 23, B1-B6).

Same load-and-validate-strictly pattern as `analysis/screener.py` and
`execution/config.py`: a frozen dataclass with `__post_init__` checks, a
`config_hash` over the whole file for audit/reproducibility, and a
per-strategy `configuration_hash` (hash of just that strategy's sub-dict)
so a `StrategySignal.configuration_hash` is traceable without recomputing
the whole file's hash.
"""
from __future__ import annotations

from collections.abc import Hashable
from dataclasses import dataclass, field, fields
from datetime import time
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import yaml

from ..backtesting.configuration import ENTRY_ORDERS
from ..hashing import hash_config
from .controls import (
    BACKTEST_ONLY_STRATEGY_IDS,
    DEFAULT_SIGNAL_VALIDITY_SESSIONS,
    KNOWN_STRATEGY_IDS,
    PAPER_CAPABLE_RESEARCH_IDS,
    STRATEGY_MODE_BACKTEST,
    STRATEGY_MODE_PAPER,
    StrategyControls,
    StrategyControlsError,
)
from .earnings_gap_intraday import EarningsGapIntradayConfig, EarningsGapIntradayConfigError

DEFAULT_STRATEGY_CONFIG_PATH = Path(__file__).resolve().parents[3] / "config" / "strategies.yaml"

# B9 activation progression. Each stage must be passed, in order, before the
# next is entered; `strategy_candidate_selection.activation_stage` in
# config/strategies.yaml records where the system currently stands.
ACTIVATION_STAGES = (
    "STAGE_1_OFFLINE_FIXTURES",
    "STAGE_2_HISTORICAL_BACKTEST",
    "STAGE_3_DAILY_READ_ONLY_CANDIDATE_LIST",
    "STAGE_4_SHADOW_RECOMMENDATION_TRACKING",
    "STAGE_5_LOCAL_PAPER_BOOK",
    "STAGE_6_SUPERVISED_ALPACA_PAPER",
    "STAGE_7_MULTI_DAY_PAPER_SOAK",
)


class StrategyConfigError(RuntimeError):
    """The strategy configuration is missing, malformed, or out of range."""


@dataclass(frozen=True)
class MomentumBreakoutConfig:
    enabled: bool
    breakout_lookback_days: int
    trend_sma_days: int
    trend_slope_lookback_days: int
    volume_lookback_days: int
    minimum_volume_ratio: float
    minimum_relative_strength: float
    maximum_breakout_extension_percent: float
    atr_period: int
    atr_stop_multiple: float
    maximum_holding_days: int
    configuration_hash: str

    def __post_init__(self) -> None:
        for name in (
            "breakout_lookback_days", "trend_sma_days", "trend_slope_lookback_days",
            "volume_lookback_days", "minimum_volume_ratio", "maximum_breakout_extension_percent",
            "atr_period", "atr_stop_multiple", "maximum_holding_days",
        ):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"momentum_breakout.{name} must be > 0")


@dataclass(frozen=True)
class MeanReversionConfig:
    enabled: bool
    mean_lookback_days: int
    zscore_entry_threshold: float
    rsi_period: int
    maximum_entry_rsi: float
    long_trend_sma_days: int
    require_price_above_long_trend: bool
    atr_period: int
    atr_stop_multiple: float
    maximum_holding_days: int
    configuration_hash: str

    def __post_init__(self) -> None:
        for name in ("mean_lookback_days", "rsi_period", "maximum_entry_rsi",
                     "long_trend_sma_days", "atr_period", "atr_stop_multiple", "maximum_holding_days"):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"mean_reversion.{name} must be > 0")
        if self.zscore_entry_threshold >= 0:
            raise StrategyConfigError("mean_reversion.zscore_entry_threshold must be negative")


@dataclass(frozen=True)
class EventCatalystConfig:
    enabled: bool
    maximum_event_age_hours: float
    minimum_volume_ratio: float
    volume_lookback_days: int
    maximum_gap_percent: float
    confirmation_window_days: int
    maximum_holding_days: int
    minimum_positive_response_percent: float
    atr_period: int
    atr_stop_multiple: float
    configuration_hash: str

    def __post_init__(self) -> None:
        for name in ("maximum_event_age_hours", "minimum_volume_ratio", "volume_lookback_days",
                     "maximum_gap_percent", "confirmation_window_days", "maximum_holding_days",
                     "minimum_positive_response_percent", "atr_period", "atr_stop_multiple"):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"event_catalyst.{name} must be > 0")


VOLATILE_SWING_SETUPS = ("A", "B")
VOLATILE_SWING_RANGE_EXITS = ("midpoint", "top")


@dataclass(frozen=True)
class VolatileSwingConfig:
    """`volatile_swing` research strategy settings (docs/volatile-swing-plan.md section 4).

    The first five fields are the tuning grid (plan 4.4); the rest are fixed by the plan. Costs and
    risk limits are carried here so the backtest engine can enforce them (Step 3); the scanner itself
    only reads the setup, ATR and holding-window fields. `enabled_setups` lets one grid configuration
    run a single setup. `configuration_hash` is empty when built in code; the loader fills it."""

    enabled: bool
    setup_a_rsi2_entry: Decimal
    setup_a_exit_sma_days: int
    setup_b_range_entry_fraction: Decimal
    setup_b_range_exit: str
    atr_period: int = 14
    atr_stop_multiple: Decimal = Decimal("3")
    maximum_holding_days: int = 5
    max_open_positions: int = 6
    risk_fraction: Decimal = Decimal("0.0075")
    max_symbol_equity_fraction: Decimal = Decimal("0.10")
    slippage_bps: Decimal = Decimal("10")
    stop_slippage_multiplier: Decimal = Decimal("2")
    enabled_setups: tuple[str, ...] = VOLATILE_SWING_SETUPS
    configuration_hash: str = ""

    def __post_init__(self) -> None:
        if not (Decimal("0") < self.setup_a_rsi2_entry < Decimal("100")):
            raise StrategyConfigError("volatile_swing.setup_a_rsi2_entry must be within (0, 100)")
        if not (Decimal("0") < self.setup_b_range_entry_fraction < Decimal("1")):
            raise StrategyConfigError("volatile_swing.setup_b_range_entry_fraction must be within (0, 1)")
        if self.setup_b_range_exit not in VOLATILE_SWING_RANGE_EXITS:
            raise StrategyConfigError(f"volatile_swing.setup_b_range_exit must be one of {VOLATILE_SWING_RANGE_EXITS}")
        for name in ("setup_a_exit_sma_days", "atr_period", "maximum_holding_days", "max_open_positions"):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"volatile_swing.{name} must be > 0")
        if self.atr_stop_multiple <= 0:
            raise StrategyConfigError("volatile_swing.atr_stop_multiple must be > 0")
        for name in ("risk_fraction", "max_symbol_equity_fraction"):
            if not (Decimal("0") < getattr(self, name) <= Decimal("1")):
                raise StrategyConfigError(f"volatile_swing.{name} must be within (0, 1]")
        if self.slippage_bps < 0:
            raise StrategyConfigError("volatile_swing.slippage_bps must be >= 0")
        if self.stop_slippage_multiplier < 1:
            raise StrategyConfigError("volatile_swing.stop_slippage_multiplier must be >= 1")
        if (not self.enabled_setups or len(set(self.enabled_setups)) != len(self.enabled_setups)
                or any(setup not in VOLATILE_SWING_SETUPS for setup in self.enabled_setups)):
            raise StrategyConfigError(
                f"volatile_swing.enabled_setups must be a non-empty, duplicate-free subset of {VOLATILE_SWING_SETUPS}"
            )


TREND_PULLBACK_ATR_SCREENS = ("top20", "none")


@dataclass(frozen=True)
class TrendPullbackConfig:
    """`trend_pullback` research strategy settings (docs/volatile-swing-v2-research-plan.md section 4, C1).

    One fixed version: there is no tuning grid. Only `atr_screen` and `entry_order` differ between the four
    pre-registered variants."""

    enabled: bool
    rsi2_entry: Decimal = Decimal("10")
    trend_sma_days: int = 200
    fast_sma_days: int = 50
    exit_sma_days: int = 5
    atr_period: int = 14
    atr_stop_multiple: Decimal = Decimal("3")
    maximum_holding_days: int = 5
    risk_fraction: Decimal = Decimal("0.0075")
    max_open_positions: int = 6
    max_symbol_equity_fraction: Decimal = Decimal("0.10")
    slippage_bps: Decimal = Decimal("10")
    stop_slippage_multiplier: Decimal = Decimal("2")
    atr_screen: str = "top20"
    entry_order: str = "limit_at_signal_close"

    def __post_init__(self) -> None:
        if not (Decimal("0") < self.rsi2_entry < Decimal("100")):
            raise StrategyConfigError("trend_pullback.rsi2_entry must be within (0, 100)")
        for name in ("trend_sma_days", "fast_sma_days", "exit_sma_days", "atr_period", "maximum_holding_days",
                     "max_open_positions"):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"trend_pullback.{name} must be > 0")
        if self.fast_sma_days >= self.trend_sma_days:
            raise StrategyConfigError("trend_pullback.fast_sma_days must be below trend_sma_days")
        if self.atr_stop_multiple <= 0:
            raise StrategyConfigError("trend_pullback.atr_stop_multiple must be > 0")
        for name in ("risk_fraction", "max_symbol_equity_fraction"):
            if not (Decimal("0") < getattr(self, name) <= Decimal("1")):
                raise StrategyConfigError(f"trend_pullback.{name} must be within (0, 1]")
        if self.slippage_bps < 0:
            raise StrategyConfigError("trend_pullback.slippage_bps must be >= 0")
        if self.stop_slippage_multiplier < 1:
            raise StrategyConfigError("trend_pullback.stop_slippage_multiplier must be >= 1")
        if self.atr_screen not in TREND_PULLBACK_ATR_SCREENS:
            raise StrategyConfigError(f"trend_pullback.atr_screen must be one of {TREND_PULLBACK_ATR_SCREENS}")
        if self.entry_order not in ENTRY_ORDERS:
            raise StrategyConfigError(f"trend_pullback.entry_order must be one of {ENTRY_ORDERS}")

    @property
    def configuration_hash(self) -> str:
        """Identity of the values, so a variant built with `dataclasses.replace` never keeps a stale hash."""
        values = {f.name: getattr(self, f.name) for f in fields(self)}
        return hash_config({"trend_pullback": {
            name: str(value) if isinstance(value, Decimal) else value for name, value in values.items()
        }})


SECTOR_REVERSAL_ATR_SCREENS = ("top20", "none")


@dataclass(frozen=True)
class SectorReversalConfig:
    """`sector_reversal` research strategy settings (docs/volatile-swing-v2-research-plan.md section 4, C2).

    One fixed version: there is no tuning grid. Only `atr_screen` and `entry_order` differ between the four
    pre-registered variants."""

    enabled: bool
    lookback_days: int = 5
    min_peers: int = 10
    bottom_fraction: Decimal = Decimal("0.10")
    trend_sma_days: int = 200
    atr_period: int = 14
    atr_stop_multiple: Decimal = Decimal("3")
    maximum_holding_days: int = 5
    risk_fraction: Decimal = Decimal("0.0075")
    max_open_positions: int = 6
    max_symbol_equity_fraction: Decimal = Decimal("0.10")
    slippage_bps: Decimal = Decimal("10")
    stop_slippage_multiplier: Decimal = Decimal("2")
    atr_screen: str = "top20"
    entry_order: str = "limit_at_signal_close"

    def __post_init__(self) -> None:
        for name in ("lookback_days", "min_peers", "trend_sma_days", "atr_period", "maximum_holding_days",
                     "max_open_positions"):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"sector_reversal.{name} must be > 0")
        if self.atr_stop_multiple <= 0:
            raise StrategyConfigError("sector_reversal.atr_stop_multiple must be > 0")
        for name in ("bottom_fraction", "risk_fraction", "max_symbol_equity_fraction"):
            if not (Decimal("0") < getattr(self, name) <= Decimal("1")):
                raise StrategyConfigError(f"sector_reversal.{name} must be within (0, 1]")
        if self.slippage_bps < 0:
            raise StrategyConfigError("sector_reversal.slippage_bps must be >= 0")
        if self.stop_slippage_multiplier < 1:
            raise StrategyConfigError("sector_reversal.stop_slippage_multiplier must be >= 1")
        if self.atr_screen not in SECTOR_REVERSAL_ATR_SCREENS:
            raise StrategyConfigError(f"sector_reversal.atr_screen must be one of {SECTOR_REVERSAL_ATR_SCREENS}")
        if self.entry_order not in ENTRY_ORDERS:
            raise StrategyConfigError(f"sector_reversal.entry_order must be one of {ENTRY_ORDERS}")

    @property
    def configuration_hash(self) -> str:
        """Identity of the values, so a variant built with `dataclasses.replace` never keeps a stale hash."""
        values = {f.name: getattr(self, f.name) for f in fields(self)}
        return hash_config({"sector_reversal": {
            name: str(value) if isinstance(value, Decimal) else value for name, value in values.items()
        }})


@dataclass(frozen=True)
class ShortlistConfig:
    """Research prefilter limits.

    `maximum_symbol_allocation_fraction` is intentionally conservative and
    must not be interpreted as the authoritative execution-risk cap. The
    tracked 8% value is below the standing 10% paper-book concentration cap;
    final risk validation remains authoritative.
    """
    maximum_candidates_per_strategy: int
    maximum_combined_shortlist: int
    maximum_symbols_to_research_per_day: int
    maximum_fresh_research_cycles_per_day: int
    minimum_signal_strength_for_research: float
    maximum_symbol_allocation_fraction: float
    minimum_candidate_allocation_fraction: float
    configuration_hash: str

    def __post_init__(self) -> None:
        for name in ("maximum_candidates_per_strategy", "maximum_combined_shortlist",
                     "maximum_symbols_to_research_per_day", "maximum_fresh_research_cycles_per_day"):
            if getattr(self, name) <= 0:
                raise StrategyConfigError(f"shortlist.{name} must be > 0")
        if not (0.0 <= self.minimum_signal_strength_for_research <= 1.0):
            raise StrategyConfigError("shortlist.minimum_signal_strength_for_research must be within [0.0, 1.0]")
        if not (0.0 < self.maximum_symbol_allocation_fraction <= 1.0):
            raise StrategyConfigError("shortlist.maximum_symbol_allocation_fraction must be within (0.0, 1.0]")
        if not (0.0 < self.minimum_candidate_allocation_fraction <= self.maximum_symbol_allocation_fraction):
            raise StrategyConfigError(
                "shortlist.minimum_candidate_allocation_fraction must be within "
                "(0.0, maximum_symbol_allocation_fraction]"
            )


@dataclass(frozen=True)
class StrategyConfig:
    version: int
    strategy_candidate_selection_enabled: bool
    activation_stage: str
    momentum_breakout: MomentumBreakoutConfig
    mean_reversion: MeanReversionConfig
    event_catalyst: EventCatalystConfig
    shortlist: ShortlistConfig
    config_hash: str
    raw: dict
    # One entry per known strategy; a strategy with no `strategy_controls` entry gets the defaults
    # (paper mode, the global stage, no allowlist, no budgets, one session of signal validity).
    controls: dict[str, StrategyControls] = field(default_factory=dict)
    # Research-only strategies (BACKTEST_ONLY_STRATEGY_IDS). Kept apart from `controls` so no paper-path
    # consumer can ever see them; each is always mode "backtest".
    backtest_only_controls: dict[str, StrategyControls] = field(default_factory=dict)
    # Paper-capable research strategies (PAPER_CAPABLE_RESEARCH_IDS), one entry each, mode "backtest" unless
    # configured. Kept apart from `controls`: only a path that asks for them by name may use them.
    research_controls: dict[str, StrategyControls] = field(default_factory=dict)
    # Optional section: None when `earnings_gap_intraday:` is absent from the file.
    earnings_gap_intraday: EarningsGapIntradayConfig | None = None
    # Optional section: None when `volatile_swing:` is absent from the file.
    volatile_swing: VolatileSwingConfig | None = None
    # Optional section: None when `trend_pullback:` is absent from the file.
    trend_pullback: TrendPullbackConfig | None = None
    # Optional section: None when `sector_reversal:` is absent from the file.
    sector_reversal: SectorReversalConfig | None = None

    def controls_for(self, strategy_id: str) -> StrategyControls:
        try:
            return self.controls[strategy_id]
        except KeyError:
            raise StrategyConfigError(f"no strategy controls for {strategy_id!r}") from None

    def research_controls_for(self, strategy_id: str) -> StrategyControls:
        try:
            return self.research_controls[strategy_id]
        except KeyError:
            raise StrategyConfigError(f"no research strategy controls for {strategy_id!r}") from None


_CONTROL_KEYS = {
    "mode", "activation_stage", "symbol_allowlist", "capital_budget_usd", "risk_budget_fraction",
    "signal_validity_sessions",
}


def _optional_decimal(value: object, name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise StrategyConfigError(f"{name} must be a number")
    try:
        parsed = Decimal(str(value))
    except InvalidOperation as exc:
        raise StrategyConfigError(f"{name} must be a number") from exc
    if not parsed.is_finite():
        raise StrategyConfigError(f"{name} must be finite")
    return parsed


def _controls_section(raw: dict) -> dict:
    # Only an absent or null section/entry means "use the defaults"; any other non-mapping value (including
    # falsy ones such as [] or false) is a malformed config and must not fall back to permissive defaults.
    section = raw.get("strategy_controls")
    if section is None:
        return {}
    if not isinstance(section, dict):
        raise StrategyConfigError("strategy_controls must be a mapping of strategy id to settings")
    return section


def _parse_control_entry(section: dict, strategy_id: str, global_stage: str, default_mode: str) -> StrategyControls:
    """One strategy's controls. A strategy may not be configured past the global stage, which stays the
    ceiling for every strategy. `default_mode` applies when the entry or its `mode` key is absent."""
    entry = section.get(strategy_id)
    if entry is None:
        entry = {}
    if not isinstance(entry, dict):
        raise StrategyConfigError(f"strategy_controls.{strategy_id} must be a mapping")
    extra = sorted(set(entry) - _CONTROL_KEYS)
    if extra:
        raise StrategyConfigError(f"strategy_controls.{strategy_id} has unknown keys: {extra}")
    stage = entry.get("activation_stage", global_stage)
    if stage not in ACTIVATION_STAGES:
        raise StrategyConfigError(f"strategy_controls.{strategy_id}.activation_stage {stage!r} is not a known stage")
    if ACTIVATION_STAGES.index(stage) > ACTIVATION_STAGES.index(global_stage):
        raise StrategyConfigError(
            f"strategy_controls.{strategy_id}.activation_stage {stage} is past the global stage {global_stage}; "
            "the global stage is the ceiling"
        )
    allowlist = entry.get("symbol_allowlist")
    if allowlist is None:
        allowlist = []
    if not isinstance(allowlist, list) or not all(isinstance(item, str) for item in allowlist):
        raise StrategyConfigError(f"strategy_controls.{strategy_id}.symbol_allowlist must be a list of symbols")
    validity = entry.get("signal_validity_sessions", DEFAULT_SIGNAL_VALIDITY_SESSIONS)
    if isinstance(validity, bool) or not isinstance(validity, int):
        raise StrategyConfigError(f"strategy_controls.{strategy_id}.signal_validity_sessions must be an integer")
    try:
        return StrategyControls(
            strategy_id=strategy_id, mode=str(entry.get("mode", default_mode)), activation_stage=stage,
            symbol_allowlist=tuple(allowlist),
            capital_budget_usd=_optional_decimal(
                entry.get("capital_budget_usd"), f"strategy_controls.{strategy_id}.capital_budget_usd"),
            risk_budget_fraction=_optional_decimal(
                entry.get("risk_budget_fraction"), f"strategy_controls.{strategy_id}.risk_budget_fraction"),
            signal_validity_sessions=validity,
        )
    except StrategyControlsError as exc:
        raise StrategyConfigError(str(exc)) from exc


def _parse_controls(raw: dict, global_stage: str) -> dict[str, StrategyControls]:
    """Build the controls of the KNOWN_STRATEGY_IDS from the optional `strategy_controls` section.
    Their default mode is `paper`."""
    section = _controls_section(raw)
    unknown = sorted(
        set(section) - set(KNOWN_STRATEGY_IDS) - set(PAPER_CAPABLE_RESEARCH_IDS) - set(BACKTEST_ONLY_STRATEGY_IDS)
    )
    if unknown:
        raise StrategyConfigError(f"strategy_controls names unknown strategies: {unknown}")
    return {
        strategy_id: _parse_control_entry(section, strategy_id, global_stage, STRATEGY_MODE_PAPER)
        for strategy_id in KNOWN_STRATEGY_IDS
    }


def _parse_research_controls(raw: dict, global_stage: str) -> dict[str, StrategyControls]:
    """Controls of the PAPER_CAPABLE_RESEARCH_IDS: the same settings and stage ceiling as any strategy
    (`live` refused), but the default mode is `backtest`, so `shadow` and `paper` are always explicit."""
    section = _controls_section(raw)
    return {
        strategy_id: _parse_control_entry(section, strategy_id, global_stage, STRATEGY_MODE_BACKTEST)
        for strategy_id in PAPER_CAPABLE_RESEARCH_IDS
    }


def _parse_backtest_only_controls(raw: dict, global_stage: str) -> dict[str, StrategyControls]:
    """Controls for research-only strategies. The only setting is `mode`, which must be `backtest`
    (the default when absent): `paper`, `shadow` and `live` are refused until a separate paper plan exists."""
    section = _controls_section(raw)
    controls: dict[str, StrategyControls] = {}
    for strategy_id in BACKTEST_ONLY_STRATEGY_IDS:
        entry = section.get(strategy_id)
        if entry is None:
            entry = {}
        if not isinstance(entry, dict):
            raise StrategyConfigError(f"strategy_controls.{strategy_id} must be a mapping")
        extra = sorted(set(entry) - {"mode"})
        if extra:
            raise StrategyConfigError(
                f"strategy_controls.{strategy_id} has unknown keys: {extra}; a backtest-only strategy takes only 'mode'"
            )
        mode = entry.get("mode", STRATEGY_MODE_BACKTEST)
        if mode != STRATEGY_MODE_BACKTEST:
            raise StrategyConfigError(
                f"strategy_controls.{strategy_id}.mode {mode!r} is refused: {strategy_id} is research-only and "
                f"must be '{STRATEGY_MODE_BACKTEST}' (paper, shadow and live need a separate, approved plan)"
            )
        try:
            controls[strategy_id] = StrategyControls(
                strategy_id=strategy_id, mode=STRATEGY_MODE_BACKTEST, activation_stage=global_stage,
            )
        except StrategyControlsError as exc:
            raise StrategyConfigError(str(exc)) from exc
    return controls


def _sub_hash(raw: dict, key: str) -> str:
    return hash_config({key: raw[key]})


def _egi_value(name: str, default: object, value: object) -> object:
    """Convert one earnings_gap_intraday YAML value to the type of its dataclass default."""
    return _typed_value(f"earnings_gap_intraday.{name}", default, value)


def _typed_value(label: str, default: object, value: object) -> object:
    """Convert one YAML value to the type of `default` (bool, int, Decimal, time or str)."""
    if isinstance(default, bool):
        if not isinstance(value, bool):
            raise StrategyConfigError(f"{label} must be true or false")
        return value
    if isinstance(default, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise StrategyConfigError(f"{label} must be an integer")
        return value
    if isinstance(default, Decimal):
        if isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise StrategyConfigError(f"{label} must be a number")
        try:
            parsed = Decimal(str(value))
        except InvalidOperation as exc:
            raise StrategyConfigError(f"{label} must be a number") from exc
        if not parsed.is_finite():
            raise StrategyConfigError(f"{label} must be finite")
        return parsed
    if isinstance(default, time):
        # Quoted "HH:MM" only: an unquoted 16:30 is read by YAML 1.1 as a base-60 integer.
        if not isinstance(value, str):
            raise StrategyConfigError(f"{label} must be a quoted 'HH:MM' string")
        try:
            parsed_time = time.fromisoformat(value)
        except ValueError as exc:
            raise StrategyConfigError(f"{label} must be a quoted 'HH:MM' string") from exc
        if parsed_time.tzinfo is not None:
            raise StrategyConfigError(f"{label} must be a naive ET wall-clock time")
        return parsed_time
    if isinstance(default, str):
        if not isinstance(value, str):
            raise StrategyConfigError(f"{label} must be a string")
        return value
    raise StrategyConfigError(f"{label} has an unsupported type")  # pragma: no cover


def _parse_earnings_gap_intraday(section: object) -> EarningsGapIntradayConfig:
    if not isinstance(section, dict):
        raise StrategyConfigError("earnings_gap_intraday must be a mapping")
    known = {f.name: f for f in fields(EarningsGapIntradayConfig)}
    unknown = sorted(set(section) - set(known))
    if unknown:
        raise StrategyConfigError(f"earnings_gap_intraday has unknown keys: {unknown}")
    values: dict[str, Any] = {name: _egi_value(name, known[name].default, value) for name, value in section.items()}
    try:
        return EarningsGapIntradayConfig(**values)
    except EarningsGapIntradayConfigError as exc:
        raise StrategyConfigError(str(exc)) from exc


_VS_REQUIRED_PROTOTYPES: dict[str, object] = {
    "enabled": True,
    "setup_a_rsi2_entry": Decimal(0),
    "setup_a_exit_sma_days": 0,
    "setup_b_range_entry_fraction": Decimal(0),
    "setup_b_range_exit": "",
}


def _parse_volatile_swing(section: object, configuration_hash: str = "") -> VolatileSwingConfig:
    """Strict parse of the `volatile_swing:` section: unknown keys are rejected, the five tuning
    fields are required, and numeric values are parsed as Decimal via their text (never a float)."""
    if not isinstance(section, dict):
        raise StrategyConfigError("volatile_swing must be a mapping")
    known = {f.name: f for f in fields(VolatileSwingConfig) if f.name != "configuration_hash"}
    unknown = sorted(set(section) - set(known))
    if unknown:
        raise StrategyConfigError(f"volatile_swing has unknown keys: {unknown}")
    missing = sorted(set(_VS_REQUIRED_PROTOTYPES) - set(section))
    if missing:
        raise StrategyConfigError(f"volatile_swing missing keys: {missing}")
    values: dict[str, Any] = {}
    for name, value in section.items():
        label = f"volatile_swing.{name}"
        if name == "enabled_setups":
            if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
                raise StrategyConfigError(f"{label} must be a list of setup ids")
            values[name] = tuple(value)
            continue
        prototype = _VS_REQUIRED_PROTOTYPES.get(name, known[name].default)
        values[name] = _typed_value(label, prototype, value)
    return VolatileSwingConfig(**values, configuration_hash=configuration_hash)


def _strict_values(label: str, config_type: type, section: object) -> dict[str, Any]:
    """Typed values of one research section: every key of `config_type` is required, unknown keys are
    rejected, and each value takes the type of the field's default (`enabled` is a bool)."""
    if not isinstance(section, dict):
        raise StrategyConfigError(f"{label} must be a mapping")
    prototypes = {f.name: True if f.name == "enabled" else f.default for f in fields(config_type)}
    unknown = sorted(set(section) - set(prototypes))
    if unknown:
        raise StrategyConfigError(f"{label} has unknown keys: {unknown}")
    missing = sorted(set(prototypes) - set(section))
    if missing:
        raise StrategyConfigError(f"{label} missing keys: {missing}")
    return {name: _typed_value(f"{label}.{name}", prototypes[name], value) for name, value in section.items()}


def _parse_trend_pullback(section: object) -> TrendPullbackConfig:
    """Strict parse of the `trend_pullback:` section."""
    return TrendPullbackConfig(**_strict_values("trend_pullback", TrendPullbackConfig, section))


def _parse_sector_reversal(section: object) -> SectorReversalConfig:
    """Strict parse of the `sector_reversal:` section."""
    return SectorReversalConfig(**_strict_values("sector_reversal", SectorReversalConfig, section))


class _UniqueKeySafeLoader(yaml.SafeLoader):
    """SafeLoader that rejects duplicate mapping keys instead of keeping the last one."""

    def construct_mapping(self, node, deep=False):  # type: ignore[no-untyped-def]
        if isinstance(node, yaml.MappingNode):
            seen: set = set()
            for key_node, _ in node.value:
                if key_node.tag == "tag:yaml.org,2002:merge":
                    continue  # merge keys are flattened by SafeConstructor below
                key = self.construct_object(key_node, deep=True)
                if isinstance(key, Hashable):
                    if key in seen:
                        raise yaml.constructor.ConstructorError(
                            None, None, f"duplicate mapping key {key!r}", key_node.start_mark
                        )
                    seen.add(key)
        return super().construct_mapping(node, deep=deep)


def _safe_load_unique(text: str):  # type: ignore[no-untyped-def]
    return yaml.load(text, Loader=_UniqueKeySafeLoader)  # noqa: S506 - SafeLoader subclass


def _read_raw(path: str | Path | None) -> dict:
    config_path = Path(path) if path else DEFAULT_STRATEGY_CONFIG_PATH
    try:
        raw = _safe_load_unique(config_path.read_text()) or {}
    except OSError as exc:
        raise StrategyConfigError(f"cannot read strategy config at {config_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise StrategyConfigError(f"invalid YAML in strategy config at {config_path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise StrategyConfigError(f"strategy config at {config_path} must be a mapping")
    return raw


def load_earnings_gap_intraday_config(path: str | Path | None = None) -> EarningsGapIntradayConfig:
    """Load and validate the `earnings_gap_intraday` section (research / backtest only).

    Fails closed: the section must be present, every key must be known, and the strategy's
    `strategy_controls` mode must be `backtest` (paper, shadow and live are refused). The global
    `activation_stage` is not changed or consulted."""
    raw = _read_raw(path)
    if raw.get("earnings_gap_intraday") is None:
        raise StrategyConfigError("strategy config has no earnings_gap_intraday section")
    selection = raw.get("strategy_candidate_selection")
    stage = selection.get("activation_stage") if isinstance(selection, dict) else None
    if stage not in ACTIVATION_STAGES:
        stage = "STAGE_2_HISTORICAL_BACKTEST"
    _parse_backtest_only_controls(raw, stage)
    return _parse_earnings_gap_intraday(raw["earnings_gap_intraday"])


def load_volatile_swing_config(path: str | Path | None = None) -> VolatileSwingConfig:
    """Load and validate the `volatile_swing` section.

    Fails closed: the section must be present, every key must be known, and its `strategy_controls`
    entry must be valid. The mode may be `backtest` (the default when absent), `shadow` or `paper`;
    `live` is refused. A configured stage past the global `activation_stage` is refused (a missing or
    unknown global stage counts as STAGE_2_HISTORICAL_BACKTEST). This returns only the scanner settings:
    a path that acts on the mode or stage must read `load_strategy_config(...).research_controls`."""
    raw = _read_raw(path)
    if raw.get("volatile_swing") is None:
        raise StrategyConfigError("strategy config has no volatile_swing section")
    selection = raw.get("strategy_candidate_selection")
    stage = selection.get("activation_stage") if isinstance(selection, dict) else None
    if stage not in ACTIVATION_STAGES:
        stage = "STAGE_2_HISTORICAL_BACKTEST"
    _parse_backtest_only_controls(raw, stage)
    _parse_research_controls(raw, stage)
    return _parse_volatile_swing(raw["volatile_swing"], _sub_hash(raw, "volatile_swing"))


def load_trend_pullback_config(path: str | Path | None = None) -> TrendPullbackConfig:
    """Load and validate the `trend_pullback` section (research / backtest only).

    Fails closed: the section must be present with exactly the known keys, and the strategy's
    `strategy_controls` mode must be `backtest` (paper, shadow and live are refused). The global
    `activation_stage` is not changed or consulted."""
    raw = _read_raw(path)
    if raw.get("trend_pullback") is None:
        raise StrategyConfigError("strategy config has no trend_pullback section")
    selection = raw.get("strategy_candidate_selection")
    stage = selection.get("activation_stage") if isinstance(selection, dict) else None
    if stage not in ACTIVATION_STAGES:
        stage = "STAGE_2_HISTORICAL_BACKTEST"
    _parse_backtest_only_controls(raw, stage)
    return _parse_trend_pullback(raw["trend_pullback"])


def load_sector_reversal_config(path: str | Path | None = None) -> SectorReversalConfig:
    """Load and validate the `sector_reversal` section (research / backtest only).

    Fails closed: the section must be present with exactly the known keys, and the strategy's
    `strategy_controls` mode must be `backtest` (paper, shadow and live are refused). The global
    `activation_stage` is not changed or consulted."""
    raw = _read_raw(path)
    if raw.get("sector_reversal") is None:
        raise StrategyConfigError("strategy config has no sector_reversal section")
    selection = raw.get("strategy_candidate_selection")
    stage = selection.get("activation_stage") if isinstance(selection, dict) else None
    if stage not in ACTIVATION_STAGES:
        stage = "STAGE_2_HISTORICAL_BACKTEST"
    _parse_backtest_only_controls(raw, stage)
    return _parse_sector_reversal(raw["sector_reversal"])


def load_strategy_config(path: str | Path | None = None) -> StrategyConfig:
    """Load and validate config/strategies.yaml. Fails closed on any problem."""
    config_path = Path(path) if path else DEFAULT_STRATEGY_CONFIG_PATH
    try:
        raw = _safe_load_unique(config_path.read_text()) or {}
    except OSError as exc:
        raise StrategyConfigError(f"cannot read strategy config at {config_path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise StrategyConfigError(f"invalid YAML in strategy config at {config_path}: {exc}") from exc

    required_top = {"version", "strategy_candidate_selection", "momentum_breakout",
                     "mean_reversion", "event_catalyst", "shortlist"}
    missing = required_top - raw.keys()
    if missing:
        raise StrategyConfigError(f"strategy config missing keys: {sorted(missing)}")

    selection = raw["strategy_candidate_selection"] or {}
    if "enabled" not in selection:
        raise StrategyConfigError("strategy config strategy_candidate_selection missing key: 'enabled'")
    if "activation_stage" not in selection:
        raise StrategyConfigError("strategy config strategy_candidate_selection missing key: 'activation_stage'")
    if selection["activation_stage"] not in ACTIVATION_STAGES:
        raise StrategyConfigError(
            f"strategy config activation_stage {selection['activation_stage']!r} not one of {ACTIVATION_STAGES}"
        )
    if bool(selection["enabled"]) and selection["activation_stage"] in (
        "STAGE_1_OFFLINE_FIXTURES", "STAGE_2_HISTORICAL_BACKTEST",
    ):
        raise StrategyConfigError(
            "strategy_candidate_selection cannot be enabled while activation_stage is still "
            "offline-fixtures or historical-backtest only"
        )

    mb = raw["momentum_breakout"] or {}
    required_mb = {"enabled", "breakout_lookback_days", "trend_sma_days", "trend_slope_lookback_days",
                   "volume_lookback_days", "minimum_volume_ratio", "minimum_relative_strength",
                   "maximum_breakout_extension_percent", "atr_period", "atr_stop_multiple",
                   "maximum_holding_days"}
    missing_mb = required_mb - mb.keys()
    if missing_mb:
        raise StrategyConfigError(f"strategy config momentum_breakout missing keys: {sorted(missing_mb)}")

    mr = raw["mean_reversion"] or {}
    required_mr = {"enabled", "mean_lookback_days", "zscore_entry_threshold", "rsi_period",
                   "maximum_entry_rsi", "long_trend_sma_days", "require_price_above_long_trend",
                   "atr_period", "atr_stop_multiple", "maximum_holding_days"}
    missing_mr = required_mr - mr.keys()
    if missing_mr:
        raise StrategyConfigError(f"strategy config mean_reversion missing keys: {sorted(missing_mr)}")

    ec = raw["event_catalyst"] or {}
    required_ec = {"enabled", "maximum_event_age_hours", "minimum_volume_ratio", "volume_lookback_days",
                   "maximum_gap_percent", "confirmation_window_days", "maximum_holding_days",
                   "minimum_positive_response_percent", "atr_period", "atr_stop_multiple"}
    missing_ec = required_ec - ec.keys()
    if missing_ec:
        raise StrategyConfigError(f"strategy config event_catalyst missing keys: {sorted(missing_ec)}")

    sl = raw["shortlist"] or {}
    required_sl = {"maximum_candidates_per_strategy", "maximum_combined_shortlist",
                   "maximum_symbols_to_research_per_day", "maximum_fresh_research_cycles_per_day",
                   "minimum_signal_strength_for_research", "maximum_symbol_allocation_fraction",
                   "minimum_candidate_allocation_fraction"}
    missing_sl = required_sl - sl.keys()
    if missing_sl:
        raise StrategyConfigError(f"strategy config shortlist missing keys: {sorted(missing_sl)}")

    egi_section = raw.get("earnings_gap_intraday")
    earnings_gap_intraday = _parse_earnings_gap_intraday(egi_section) if egi_section is not None else None
    vs_section = raw.get("volatile_swing")
    volatile_swing = (
        _parse_volatile_swing(vs_section, _sub_hash(raw, "volatile_swing")) if vs_section is not None else None
    )
    tp_section = raw.get("trend_pullback")
    trend_pullback = _parse_trend_pullback(tp_section) if tp_section is not None else None
    sr_section = raw.get("sector_reversal")
    sector_reversal = _parse_sector_reversal(sr_section) if sr_section is not None else None
    backtest_only_controls = _parse_backtest_only_controls(raw, selection["activation_stage"])
    research_controls = _parse_research_controls(raw, selection["activation_stage"])

    return StrategyConfig(
        version=raw["version"],
        strategy_candidate_selection_enabled=bool(selection["enabled"]),
        activation_stage=selection["activation_stage"],
        momentum_breakout=MomentumBreakoutConfig(
            enabled=bool(mb["enabled"]),
            breakout_lookback_days=int(mb["breakout_lookback_days"]),
            trend_sma_days=int(mb["trend_sma_days"]),
            trend_slope_lookback_days=int(mb["trend_slope_lookback_days"]),
            volume_lookback_days=int(mb["volume_lookback_days"]),
            minimum_volume_ratio=float(mb["minimum_volume_ratio"]),
            minimum_relative_strength=float(mb["minimum_relative_strength"]),
            maximum_breakout_extension_percent=float(mb["maximum_breakout_extension_percent"]),
            atr_period=int(mb["atr_period"]),
            atr_stop_multiple=float(mb["atr_stop_multiple"]),
            maximum_holding_days=int(mb["maximum_holding_days"]),
            configuration_hash=_sub_hash(raw, "momentum_breakout"),
        ),
        mean_reversion=MeanReversionConfig(
            enabled=bool(mr["enabled"]),
            mean_lookback_days=int(mr["mean_lookback_days"]),
            zscore_entry_threshold=float(mr["zscore_entry_threshold"]),
            rsi_period=int(mr["rsi_period"]),
            maximum_entry_rsi=float(mr["maximum_entry_rsi"]),
            long_trend_sma_days=int(mr["long_trend_sma_days"]),
            require_price_above_long_trend=bool(mr["require_price_above_long_trend"]),
            atr_period=int(mr["atr_period"]),
            atr_stop_multiple=float(mr["atr_stop_multiple"]),
            maximum_holding_days=int(mr["maximum_holding_days"]),
            configuration_hash=_sub_hash(raw, "mean_reversion"),
        ),
        event_catalyst=EventCatalystConfig(
            enabled=bool(ec["enabled"]),
            maximum_event_age_hours=float(ec["maximum_event_age_hours"]),
            minimum_volume_ratio=float(ec["minimum_volume_ratio"]),
            volume_lookback_days=int(ec["volume_lookback_days"]),
            maximum_gap_percent=float(ec["maximum_gap_percent"]),
            confirmation_window_days=int(ec["confirmation_window_days"]),
            maximum_holding_days=int(ec["maximum_holding_days"]),
            minimum_positive_response_percent=float(ec["minimum_positive_response_percent"]),
            atr_period=int(ec["atr_period"]),
            atr_stop_multiple=float(ec["atr_stop_multiple"]),
            configuration_hash=_sub_hash(raw, "event_catalyst"),
        ),
        shortlist=ShortlistConfig(
            maximum_candidates_per_strategy=int(sl["maximum_candidates_per_strategy"]),
            maximum_combined_shortlist=int(sl["maximum_combined_shortlist"]),
            maximum_symbols_to_research_per_day=int(sl["maximum_symbols_to_research_per_day"]),
            maximum_fresh_research_cycles_per_day=int(sl["maximum_fresh_research_cycles_per_day"]),
            minimum_signal_strength_for_research=float(sl["minimum_signal_strength_for_research"]),
            maximum_symbol_allocation_fraction=float(sl["maximum_symbol_allocation_fraction"]),
            minimum_candidate_allocation_fraction=float(sl["minimum_candidate_allocation_fraction"]),
            configuration_hash=_sub_hash(raw, "shortlist"),
        ),
        config_hash=hash_config(raw),
        raw=raw,
        controls=_parse_controls(raw, selection["activation_stage"]),
        backtest_only_controls=backtest_only_controls,
        research_controls=research_controls,
        earnings_gap_intraday=earnings_gap_intraday,
        volatile_swing=volatile_swing,
        trend_pullback=trend_pullback,
        sector_reversal=sector_reversal,
    )

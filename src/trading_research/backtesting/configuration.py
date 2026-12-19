"""Strict configuration for the minimum historical control harness."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from ..evidence_providers.economic_calendar import EconomicEventBlackoutConfiguration
from ..paper_books.config import PartialProfitSection
from .models import BacktestError

AMBIGUITY_CONSERVATIVE_STOP_FIRST = "CONSERVATIVE_STOP_FIRST"
ENTRY_ORDER_LIMIT_AT_SIGNAL_CLOSE = "limit_at_signal_close"
ENTRY_ORDER_NEXT_OPEN = "next_open"
ENTRY_ORDERS = (ENTRY_ORDER_LIMIT_AT_SIGNAL_CLOSE, ENTRY_ORDER_NEXT_OPEN)


@dataclass(frozen=True)
class BacktestConfiguration:
    start_date: date
    end_date: date
    symbols: tuple[str, ...]
    initial_cash: Decimal
    atr_period: int = 14
    initial_stop_multiple: Decimal = Decimal("2")
    initial_target_multiple: Decimal = Decimal("3")
    risk_fraction: Decimal = Decimal("0.01")
    max_daily_loss_fraction: Decimal = Decimal("0.03")
    max_drawdown_fraction: Decimal = Decimal("0.15")
    slippage_bps: Decimal = Decimal("0")
    fee_per_order: Decimal = Decimal("0")
    maximum_holding_market_days: int = 20
    ambiguity_policy: str = AMBIGUITY_CONSERVATIVE_STOP_FIRST
    partial_profit: PartialProfitSection = PartialProfitSection()
    economic_event_blackout: EconomicEventBlackoutConfiguration = EconomicEventBlackoutConfiguration(
        enabled=False, before_minutes=30, after_minutes=30, minimum_importance="HIGH",
        markets=("US",), blocked_categories=("FOMC", "CPI", "NONFARM_PAYROLLS"),
    )
    benchmark_symbol: str | None = None
    # Opt-in engine options (volatile-swing plan, Step 3). Every default preserves the legacy behaviour and
    # is left out of the configuration hash, so existing run IDs are unchanged.
    trailing_stop: bool = True  # False: the stop is never ratcheted up
    use_target: bool = True  # False: no target is set and the target branch is skipped
    max_open_positions: int | None = None  # new entries are rejected once this many positions are open
    max_symbol_equity_fraction: Decimal | None = None  # caps one position's notional at this share of equity
    stop_slippage_multiplier: Decimal = Decimal("1")  # scales slippage on STOP and STOP_GAP exits only
    # "next_open": a market buy at the next session's open plus slippage, whatever the signal's limit price.
    entry_order: str = ENTRY_ORDER_LIMIT_AT_SIGNAL_CLOSE
    # Limit entries only. True: slippage is charged on top of the limit when the open is at or above it, so the
    # fill may exceed the limit by the slippage. This is a cost model, not an order price. False: the fill
    # is clamped to the limit.
    entry_slippage_on_clamped_limit: bool = False
    # True: the first session that opens at or beyond the drawdown limit blocks every later entry of the run.
    drawdown_latch: bool = False

    def __post_init__(self) -> None:
        if self.end_date < self.start_date or not self.symbols:
            raise BacktestError("backtest date range and symbols are required")
        if self.initial_cash <= 0 or self.atr_period <= 0:
            raise BacktestError("initial_cash and atr_period must be positive")
        for multiple in (self.initial_stop_multiple, self.initial_target_multiple):
            if not multiple.is_finite() or multiple <= 0:
                raise BacktestError("initial_stop_multiple and initial_target_multiple must be positive")
        for value in (self.risk_fraction, self.max_daily_loss_fraction, self.max_drawdown_fraction):
            if not (Decimal("0") < value < Decimal("1")):
                raise BacktestError("risk fractions must be in (0,1)")
        if self.slippage_bps < 0 or self.fee_per_order < 0:
            raise BacktestError("slippage and fees must be non-negative")
        if self.max_open_positions is not None and (
            isinstance(self.max_open_positions, bool) or self.max_open_positions <= 0
        ):
            raise BacktestError("max_open_positions must be a positive integer when set")
        if self.max_symbol_equity_fraction is not None and not (
            Decimal("0") < self.max_symbol_equity_fraction <= Decimal("1")
        ):
            raise BacktestError("max_symbol_equity_fraction must be in (0,1] when set")
        if not self.stop_slippage_multiplier.is_finite() or self.stop_slippage_multiplier < 1:
            raise BacktestError("stop_slippage_multiplier must be at least 1")
        if self.entry_order not in ENTRY_ORDERS:
            raise BacktestError(f"entry_order must be one of {', '.join(ENTRY_ORDERS)}")
        if self.ambiguity_policy != AMBIGUITY_CONSERVATIVE_STOP_FIRST:
            raise BacktestError("only conservative stop-first ambiguity handling is supported")

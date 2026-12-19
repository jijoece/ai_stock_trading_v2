"""Daily-bar backtest engine dedicated to deterministic risk controls.

Signals are generated after a close and become eligible only on the next
session. Positions that existed at a bar's open are checked against that
bar's range. If stop and favorable exits are both touched, the stop wins.

A `next_open` (market-at-open) entry is decided on the book as it stood at the open:
it cannot use a slot, cash or equity that an exit later in that session released,
and it is admitted before any same-session limit entry, whose fill depends on the
session's low. It still keeps the slot order: every higher-ranked limit entry for a
symbol not held at the open counts as a taken slot, whether or not it later fills.
Bought at the open, it then holds the rest of its entry bar, so its stop, partial
profit and target can trigger that same session. In a run that uses `next_open`, a
scheduled exit (a pending signal exit or the time exit) sells at the open before an
intraday stop is considered, so the slot it frees is known at the open. An open that
gaps down far enough for the engine's ATR stop to reach zero keeps a strategy stop
below the fill; without one the entry is rejected as `INVALID_ATR_RISK_LEVELS`.
"""
from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import ROUND_FLOOR, Decimal

from ..analysis.indicators import OHLCBar, average_true_range, atr_risk_levels
from ..evidence_providers.economic_calendar import evaluate_economic_event_blackout
from ..hashing import ConfigHashError, hash_config
from ..paper_books.lifecycle_state import calculate_partial_close_quantity
from .configuration import (
    ENTRY_ORDER_LIMIT_AT_SIGNAL_CLOSE, ENTRY_ORDER_NEXT_OPEN, BacktestConfiguration,
)
from .data_provider import HistoricalDataProvider
from .models import (
    SIGNAL_EXIT_FLAGGED_SESSION, BacktestDailyState, BacktestError, BacktestFill, BacktestResult,
    EntrySignal, HistoricalBar, SignalExitRule, signal_exit_holds,
)
from .reports import build_report

BACKTEST_CODE_VERSION = "advanced-risk-backtest-v2-fill-sequence"


@dataclass
class _Position:
    position_id: str
    symbol: str
    quantity: Decimal
    original_quantity: Decimal
    entry_price: Decimal
    entry_date: object
    entry_session_index: int
    entry_atr: Decimal
    stop: Decimal
    target: Decimal | None  # None when the configuration sets `use_target=False`
    highest: Decimal
    maximum_holding_sessions: int
    partial_stage: int = 0
    signal_exit: SignalExitRule | None = None
    # Set after a close on which `signal_exit` held; the sale happens at the next session's open.
    signal_exit_pending: bool = False


def _signal_row(signal: EntrySignal) -> dict:
    row = {
        "signal_id": signal.signal_id, "symbol": signal.symbol,
        "generated_after_session": signal.generated_after_session.isoformat(),
        "limit_price": str(signal.limit_price), "quantity_hint": str(signal.quantity_hint),
        "initial_stop_reference": str(signal.initial_stop_reference) if signal.initial_stop_reference is not None else None,
        "target_reference": str(signal.target_reference) if signal.target_reference is not None else None,
        "maximum_holding_sessions": signal.maximum_holding_sessions,
    }
    # Only a signal that carries a signal exit gains this key, so legacy signal sets hash exactly as before.
    if signal.signal_exit is not None:
        row["signal_exit"] = {
            "kind": signal.signal_exit.kind, "sma_days": signal.signal_exit.sma_days,
            "level": str(signal.signal_exit.level) if signal.signal_exit.level is not None else None,
        }
    # Likewise only a ranked signal gains this key: the rank changes which signal fills a contested slot.
    if signal.entry_priority is not None:
        row["entry_priority"] = signal.entry_priority
    if signal.entry_order is not None:
        row["entry_order"] = signal.entry_order
    return row


def _entry_order(signal: EntrySignal) -> tuple:
    """Entry processing order: by signal session, then the strategy's rank when given (ranked before
    unranked), then signal id. With no ranks this is exactly the legacy (session, signal id) order."""
    priority = signal.entry_priority
    return (signal.generated_after_session, priority is None, priority or 0, signal.signal_id)


def _signal_set_hash(signals: tuple[EntrySignal, ...]) -> str:
    """Milestone 24 Part C1: distinct signal sets must produce distinct
    backtest run IDs, so the run identity cannot collapse two different
    inputs onto one persisted row."""
    rows = sorted((_signal_row(signal) for signal in signals), key=lambda row: row["signal_id"])
    return hash_config({"signals": rows})


def _non_default_engine_options(config: BacktestConfiguration) -> dict:
    """Opt-in engine options that differ from their defaults. Empty for every legacy configuration."""
    options: dict = {}
    if not config.trailing_stop:
        options["trailing_stop"] = False
    if not config.use_target:
        options["use_target"] = False
    if config.max_open_positions is not None:
        options["max_open_positions"] = config.max_open_positions
    if config.max_symbol_equity_fraction is not None:
        options["max_symbol_equity_fraction"] = config.max_symbol_equity_fraction
    if config.stop_slippage_multiplier != Decimal("1"):
        options["stop_slippage_multiplier"] = config.stop_slippage_multiplier
    if config.entry_order != ENTRY_ORDER_LIMIT_AT_SIGNAL_CLOSE:
        options["entry_order"] = config.entry_order
    if config.entry_slippage_on_clamped_limit:
        options["entry_slippage_on_clamped_limit"] = True
    if config.drawdown_latch:
        options["drawdown_latch"] = True
    return options


def _configuration_hash(config: BacktestConfiguration) -> str:
    payload = _configuration_payload(config)
    options = _non_default_engine_options(config)
    # Added only when something is non-default, so existing run IDs and configuration hashes are unchanged.
    if options:
        payload["engine_options"] = options
    return hash_config(payload)


def _configuration_payload(config: BacktestConfiguration) -> dict:
    return {
        "start_date": config.start_date.isoformat(), "end_date": config.end_date.isoformat(),
        "symbols": config.symbols, "initial_cash": config.initial_cash,
        "atr_period": config.atr_period, "initial_stop_multiple": config.initial_stop_multiple,
        "initial_target_multiple": config.initial_target_multiple, "risk_fraction": config.risk_fraction,
        "max_daily_loss_fraction": config.max_daily_loss_fraction,
        "max_drawdown_fraction": config.max_drawdown_fraction, "slippage_bps": config.slippage_bps,
        "fee_per_order": config.fee_per_order, "maximum_holding_market_days": config.maximum_holding_market_days,
        "ambiguity_policy": config.ambiguity_policy,
        "partial_profit": {
            "enabled": config.partial_profit.enabled,
            "minimum_remaining_quantity": config.partial_profit.minimum_remaining_quantity,
            "stages": tuple((stage.stage, stage.trigger_r_multiple, stage.close_fraction) for stage in config.partial_profit.stages),
        },
        "blackout": {
            "enabled": config.economic_event_blackout.enabled,
            "before_minutes": config.economic_event_blackout.before_minutes,
            "after_minutes": config.economic_event_blackout.after_minutes,
            "minimum_importance": config.economic_event_blackout.minimum_importance,
            "markets": config.economic_event_blackout.markets,
            "blocked_categories": config.economic_event_blackout.blocked_categories,
        },
        "benchmark_symbol": config.benchmark_symbol,
        "code_version": BACKTEST_CODE_VERSION,
    }


STOP_EXIT_REASONS = ("STOP_GAP", "HARD_OR_TRAILING_STOP")


def _fill_id(order_id: str, side: str, market_date, quantity: Decimal) -> str:
    raw = f"{order_id}:{side}:{market_date.isoformat()}:{quantity}"
    return "bt-fill-" + hashlib.sha256(raw.encode()).hexdigest()[:32]


def _sell(
    *, position: _Position, quantity: Decimal, price: Decimal, reason: str,
    market_date, cash: Decimal, realized_pnl: Decimal, fills: list[BacktestFill],
    order_suffix: str, config: BacktestConfiguration,
) -> tuple[Decimal, Decimal]:
    if quantity <= 0 or quantity > position.quantity:
        raise BacktestError("invalid deterministic SELL quantity")
    slippage_bps = config.slippage_bps
    # Stop-triggered exits can be modelled as costlier than a routine sale. At the default multiplier of 1
    # this branch is skipped, so the arithmetic is exactly the legacy computation.
    if reason in STOP_EXIT_REASONS and config.stop_slippage_multiplier != Decimal("1"):
        slippage_bps = slippage_bps * config.stop_slippage_multiplier
    slipped = price * (Decimal("1") - slippage_bps / Decimal("10000"))
    proceeds = quantity * slipped - config.fee_per_order
    cash += proceeds
    realized_pnl += (slipped - position.entry_price) * quantity - config.fee_per_order
    order_id = f"bt-order-{position.symbol}-{position.entry_date}-{order_suffix}"
    fills.append(BacktestFill(
        fill_id=_fill_id(order_id, "SELL", market_date, quantity), order_id=order_id,
        symbol=position.symbol, side="SELL", quantity=quantity, fill_price=slipped,
        fees=config.fee_per_order, slippage=(price - slipped) * quantity,
        market_date=market_date, exit_reason=reason, fill_sequence=len(fills) + 1,
        position_id=position.position_id,
    ))
    position.quantity -= quantity
    return cash, realized_pnl


def run_backtest(
    *, configuration: BacktestConfiguration, data_provider: HistoricalDataProvider,
    signals: tuple[EntrySignal, ...], economic_events=(), conn=None,
    strategy_id: str | None = None, strategy_version: str | None = None,
    strategy_config_hash: str | None = None, run_context: dict | None = None,
    history_start: date | None = None,
    signal_exit_flags: Mapping[str, Collection[date]] | None = None,
) -> BacktestResult:
    """`history_start`, when given, loads bars from that earlier date so indicators (ATR) have the
    warm-up history they need, while sessions, daily states and the benchmark return still cover only
    `configuration.start_date..end_date`. Omitted, the run behaves exactly as before.

    `signal_exit_flags` (symbol -> sessions on whose close the exit holds) decides `flagged_session`
    signal exits and is required when any signal carries one. It is part of the run identity."""
    config = configuration
    if history_start is not None and history_start > config.start_date:
        raise BacktestError("history_start must not be after the configuration start_date")
    config_hash = _configuration_hash(config)
    signal_set_hash = _signal_set_hash(signals)
    # Milestone 24 Part C1: run identity must include the signal set, not
    # just the configuration — two different signal sets run against the
    # same configuration must never collide onto one persisted run ID.
    identity: dict = {
        "configuration_hash": config_hash, "signal_set_hash": signal_set_hash,
        "code_version": BACKTEST_CODE_VERSION,
    }
    # Optional caller-supplied provenance (e.g. a historical data snapshot
    # hash and screening profile). Absent => the legacy identity is unchanged.
    if run_context is not None:
        try:
            identity["run_context"] = hash_config(run_context)
        except ConfigHashError as exc:
            raise BacktestError(f"run_context must contain only canonical hashable values: {exc}") from exc
    # The warm-up date changes which bars indicators see, so it is part of the run identity; absent
    # (the legacy default) the identity is unchanged.
    if history_start is not None:
        identity["history_start"] = history_start.isoformat()
    exit_flags: dict[str, frozenset[date]] = {}
    if signal_exit_flags is not None:
        exit_flags = {symbol: frozenset(signal_exit_flags.get(symbol, ())) for symbol in config.symbols}
        digest = hashlib.sha256()
        for symbol in sorted(exit_flags):
            days = ",".join(day.isoformat() for day in sorted(exit_flags[symbol]))
            digest.update(f"{symbol}:{days};".encode())
        identity["signal_exit_flags"] = digest.hexdigest()
    elif any(s.signal_exit is not None and s.signal_exit.kind == SIGNAL_EXIT_FLAGGED_SESSION for s in signals):
        raise BacktestError("signals carry a flagged_session exit but no signal_exit_flags were given")
    # Market-at-open entries changed semantics (open-time admission, entry-day stops, scheduled exits sold at
    # the open before the stop). Only runs that use them gain this key, so limit-only run IDs are unchanged.
    uses_next_open = config.entry_order == ENTRY_ORDER_NEXT_OPEN or any(
        s.entry_order == ENTRY_ORDER_NEXT_OPEN for s in signals
    )
    if uses_next_open:
        identity["next_open_semantics"] = "open-snapshot-entry-day-stop-scheduled-open-exits"
    input_hash = hash_config(identity)
    run_id = "backtest-" + hashlib.sha256(input_hash.encode()).hexdigest()[:32]
    final_as_of = datetime.combine(config.end_date, time(23, 59, 59), tzinfo=timezone.utc)
    bars_by_symbol: dict[str, tuple[HistoricalBar, ...]] = {}
    for symbol in config.symbols:
        bars = data_provider.bars(
            symbol=symbol, start=history_start or config.start_date, end=config.end_date, as_of=final_as_of,
        )
        if not bars:
            raise BacktestError(f"empty historical dataset for {symbol}")
        if any(bar.available_at > final_as_of for bar in bars):
            raise BacktestError("historical provider returned a future-available bar")
        bars_by_symbol[symbol] = bars

    # Warm-up bars feed indicators only; the simulated sessions are the reporting window's.
    sessions = sorted({
        bar.session_date for bars in bars_by_symbol.values() for bar in bars if bar.session_date >= config.start_date
    })
    if not sessions:
        raise BacktestError("historical dataset has no sessions")
    bar_maps = {symbol: {bar.session_date: bar for bar in bars} for symbol, bars in bars_by_symbol.items()}
    session_index = {session: index for index, session in enumerate(sessions)}

    eligible_signals: dict[object, list[EntrySignal]] = {}
    rejected: list[dict] = []
    for signal in sorted(signals, key=_entry_order):
        if signal.symbol not in bars_by_symbol:
            rejected.append({"signal_id": signal.signal_id, "reason": "UNKNOWN_SYMBOL"})
            continue
        next_sessions = [
            bar.session_date for bar in bars_by_symbol[signal.symbol]
            if bar.session_date > signal.generated_after_session and bar.session_date >= config.start_date
        ]
        if not next_sessions:
            rejected.append({"signal_id": signal.signal_id, "reason": "NO_NEXT_SESSION"})
            continue
        eligible_signals.setdefault(next_sessions[0], []).append(signal)

    cash = config.initial_cash
    realized = Decimal("0")
    peak_equity = config.initial_cash
    positions: dict[str, _Position] = {}
    fills: list[BacktestFill] = []
    daily_states: list[BacktestDailyState] = []
    breach_sessions: list[date] = []
    latched_session: date | None = None  # only ever set under `drawdown_latch`
    unresolved: list[str] = []
    previous_closes: dict[str, Decimal] = {}

    # Per-symbol bar lists and session -> index maps, used only by signal exits (SMA over the closes up to
    # and including the evaluated session). Nothing after that session is ever read.
    bar_positions = {
        symbol: {bar.session_date: index for index, bar in enumerate(bars)} for symbol, bars in bars_by_symbol.items()
    }

    def rule_holds_on(rule: SignalExitRule, symbol: str, session: date) -> bool:
        index = bar_positions[symbol].get(session)
        if index is None:
            return False
        if rule.kind == SIGNAL_EXIT_FLAGGED_SESSION:
            return session in exit_flags.get(symbol, ())
        return signal_exit_holds(rule, bars_by_symbol[symbol], index)

    def mark_equity(date_value, price_kind: str = "close") -> tuple[Decimal, Decimal]:
        market_value = Decimal("0")
        unrealized = Decimal("0")
        for symbol, position in positions.items():
            bar = bar_maps[symbol].get(date_value)
            price = getattr(bar, price_kind) if bar is not None else previous_closes.get(symbol)
            if price is None:
                raise BacktestError(f"missing point-in-time mark for open {symbol} position")
            market_value += position.quantity * price
            unrealized += position.quantity * (price - position.entry_price)
        return cash + market_value, unrealized

    # Intraday bookkeeping for `next_open` entries, reset every session. A market-at-open entry is decided at
    # the open, so it must not use a slot, cash or equity released by an exit later in that session (a stop
    # touched intraday, a partial profit or a target). Exits at the open (stop gap, a pending signal exit, the
    # time exit) happened before it and do count. Limit entries ignore these and keep the legacy behaviour.
    intraday_closed: set[str] = set()
    intraday_cash = Decimal("0")  # net proceeds of this session's intraday sells
    intraday_open_value = Decimal("0")  # the same shares marked at this session's open

    def sell_intraday(
        position: _Position, quantity: Decimal, price: Decimal, reason: str, order_suffix: str,
        bar: HistoricalBar, current_date: date,
    ) -> None:
        nonlocal cash, realized, intraday_cash, intraday_open_value
        cash_before = cash
        cash, realized = _sell(
            position=position, quantity=quantity, price=price, reason=reason, market_date=current_date,
            cash=cash, realized_pnl=realized, fills=fills, order_suffix=order_suffix, config=config,
        )
        intraday_cash += cash - cash_before
        intraday_open_value += quantity * bar.open
        if position.quantity == 0:
            intraday_closed.add(position.symbol)
            del positions[position.symbol]

    def hold_through_bar(symbol: str, position: _Position, bar: HistoricalBar, current_date: date) -> None:
        """The position survived the bar's open and its stop: judge its close-based exit, then partial
        profit, the target and the trailing stop, in that order."""
        # Judge the close-based exit now; it executes at the next open.
        if position.signal_exit is not None and rule_holds_on(position.signal_exit, symbol, current_date):
            position.signal_exit_pending = True

        risk_per_share = position.entry_price - (
            position.entry_price - position.entry_atr * config.initial_stop_multiple
        )
        high_r = (bar.high - position.entry_price) / risk_per_share
        partial = None
        if config.partial_profit.enabled:
            for stage in config.partial_profit.stages:
                if stage.stage > position.partial_stage and high_r >= stage.trigger_r_multiple:
                    quantity = calculate_partial_close_quantity(
                        original_quantity=position.original_quantity,
                        close_fraction=stage.close_fraction,
                        available_unreserved_quantity=position.quantity,
                        current_remaining_quantity=position.quantity,
                        minimum_remaining_quantity=config.partial_profit.minimum_remaining_quantity,
                    )
                    partial = (stage, quantity)
                    break
        if partial is not None:
            stage, quantity = partial
            position.partial_stage = stage.stage
            if quantity > 0:
                trigger_price = position.entry_price + risk_per_share * stage.trigger_r_multiple
                sell_intraday(position, quantity, trigger_price, "PARTIAL_PROFIT", f"partial-{stage.stage}", bar, current_date)
                return
            unresolved.append(f"{current_date}:{symbol}:PARTIAL_STAGE_ZERO_SHARES:{stage.stage}")

        if position.target is not None and bar.high >= position.target:
            sell_intraday(position, position.quantity, position.target, "FINAL_TARGET", "target", bar, current_date)
            return

        if not config.trailing_stop:
            return  # opt-in: the initial stop is never ratcheted
        position.highest = max(position.highest, bar.high)
        history = [item for item in bars_by_symbol[symbol] if item.session_date <= current_date]
        atr = average_true_range(tuple(
            OHLCBar(item.session_date, item.high, item.low, item.close) for item in history
        ), period=config.atr_period)
        if atr is not None:
            candidate = position.highest - atr * config.initial_stop_multiple
            position.stop = max(position.stop, candidate)

    for current_date in sessions:
        start_equity, _ = mark_equity(current_date, "open")
        intraday_closed.clear()
        intraday_cash = Decimal("0")
        intraday_open_value = Decimal("0")

        # Existing positions own the entire current bar and are evaluated
        # before any next-session entries are created.
        for symbol in sorted(tuple(positions)):
            position = positions[symbol]
            bar = bar_maps[symbol].get(current_date)
            if bar is None:
                unresolved.append(f"{current_date}:{symbol}:MISSING_POSITION_BAR")
                continue
            held_sessions = session_index[current_date] - position.entry_session_index
            reason = None
            exit_price = None
            if bar.open <= position.stop:
                reason, exit_price = "STOP_GAP", bar.open
            elif uses_next_open and position.signal_exit_pending:
                # A run with market-at-open entries sells a scheduled exit at the open, before the session
                # low exists, so its freed slot and proceeds never depend on a later price.
                reason, exit_price = "SIGNAL_EXIT", bar.open
            elif uses_next_open and held_sessions >= position.maximum_holding_sessions:
                reason, exit_price = "MAXIMUM_HOLDING_PERIOD", bar.open
            elif bar.low <= position.stop:
                reason, exit_price = "HARD_OR_TRAILING_STOP", position.stop
            elif position.signal_exit_pending:
                # Plan 4.7 order: stop gap, stop, then a signal exit set on the prior close, then the time exit.
                reason, exit_price = "SIGNAL_EXIT", bar.open
            elif held_sessions >= position.maximum_holding_sessions:
                reason, exit_price = "MAXIMUM_HOLDING_PERIOD", bar.open

            if reason is not None:
                assert exit_price is not None
                if reason == "HARD_OR_TRAILING_STOP":
                    # Touched intraday, after the open: tracked so market-at-open entries cannot reuse it.
                    sell_intraday(position, position.quantity, exit_price, reason, reason, bar, current_date)
                    continue
                cash, realized = _sell(
                    position=position, quantity=position.quantity, price=exit_price, reason=reason,
                    market_date=current_date, cash=cash, realized_pnl=realized, fills=fills,
                    order_suffix=reason, config=config,
                )
                del positions[symbol]
                continue

            hold_through_bar(symbol, position, bar, current_date)

        pre_entry_equity, _ = mark_equity(current_date, "open")
        daily_fraction = (pre_entry_equity - start_equity) / start_equity if start_equity > 0 else Decimal("0")
        current_drawdown = (pre_entry_equity - peak_equity) / peak_equity
        # The book as it stood at the open, before this session's intraday exits: market-at-open entries
        # are sized and admitted on it.
        open_equity = pre_entry_equity - intraday_cash + intraday_open_value
        open_daily_fraction = (open_equity - start_equity) / start_equity if start_equity > 0 else Decimal("0")
        open_drawdown = (open_equity - peak_equity) / peak_equity
        # A breach at the open that a later intraday exit (a target) repaired still counts wherever the engine
        # acts on opening drawdown: it refuses market-at-open entries and trips the latch. The ledger records
        # it too, so reports see that breach. Limit-only runs without the latch gate only on `current_drawdown`,
        # so their ledger (and the v1 golden) is unchanged.
        opening_breach_counts = uses_next_open or config.drawdown_latch
        breached = current_drawdown <= -config.max_drawdown_fraction or (
            opening_breach_counts and open_drawdown <= -config.max_drawdown_fraction
        )
        if breached:
            breach_sessions.append(current_date)
        if config.drawdown_latch and latched_session is None and breached:
            latched_session = current_date

        # Market-at-open orders execute at the open, before any resting limit can trigger, so they are
        # admitted first: whether a limit fills depends on the session's low, which an opening decision must
        # not see. The slot order still holds: a market-at-open order counts every higher-ranked limit order
        # for a symbol not held at the open as a taken slot, filled or not, so it never displaces one. A
        # higher-ranked limit order for the same symbol claims that symbol the same way, so the lower-ranked
        # market-at-open order for it is refused as already open. The sort is stable, so a book with one
        # entry order keeps its legacy processing order.
        ranked_signals = eligible_signals.get(current_date, [])
        held_at_open = positions.keys() | intraday_closed
        limits_ahead: set[str] = set()
        reserved_ahead: dict[int, frozenset[str]] = {}
        symbol_claimed_ahead: set[int] = set()
        for signal in ranked_signals:
            if (signal.entry_order or config.entry_order) == ENTRY_ORDER_NEXT_OPEN:
                reserved_ahead[id(signal)] = frozenset(limits_ahead)
                if signal.symbol in limits_ahead:
                    symbol_claimed_ahead.add(id(signal))
            elif signal.symbol not in held_at_open:
                limits_ahead.add(signal.symbol)
        session_signals = sorted(
            ranked_signals, key=lambda item: (item.entry_order or config.entry_order) != ENTRY_ORDER_NEXT_OPEN,
        )
        for signal in session_signals:
            market_entry = (signal.entry_order or config.entry_order) == ENTRY_ORDER_NEXT_OPEN
            if (
                signal.symbol in positions
                or (market_entry and signal.symbol in intraday_closed)
                or id(signal) in symbol_claimed_ahead
            ):
                rejected.append({"signal_id": signal.signal_id, "reason": "POSITION_ALREADY_OPEN"})
                continue
            # A reserved symbol already bought this session (by a market-at-open order) is counted once, as held.
            held = len(positions) + (
                len((intraday_closed | reserved_ahead[id(signal)]) - positions.keys()) if market_entry else 0
            )
            if config.max_open_positions is not None and held >= config.max_open_positions:
                rejected.append({
                    "signal_id": signal.signal_id, "reason": "MAX_OPEN_POSITIONS", "market_date": current_date,
                })
                continue
            if (open_daily_fraction if market_entry else daily_fraction) <= -config.max_daily_loss_fraction:
                rejected.append({
                    "signal_id": signal.signal_id, "reason": "DAILY_LOSS_LIMIT", "market_date": current_date,
                })
                continue
            if market_entry:
                # A latch set this session came from intraday losses, after the open.
                drawdown_blocked = (
                    (latched_session is not None and latched_session < current_date)
                    or open_drawdown <= -config.max_drawdown_fraction
                )
            else:
                drawdown_blocked = (
                    latched_session is not None or current_drawdown <= -config.max_drawdown_fraction
                )
            if drawdown_blocked:
                # The date lets reports tell blocked periods from resumed ones: by default the breaker
                # re-reads opening drawdown every session; only `drawdown_latch` keeps it tripped.
                rejected.append({
                    "signal_id": signal.signal_id, "reason": "DRAWDOWN_LIMIT", "market_date": current_date,
                })
                continue
            entry_as_of = datetime.combine(current_date, time(14, 30), tzinfo=timezone.utc)
            blackout = evaluate_economic_event_blackout(
                as_of=entry_as_of, events=tuple(economic_events) if economic_events is not None else None,
                configuration=config.economic_event_blackout,
            )
            if not blackout.allowed:
                rejected.append({"signal_id": signal.signal_id, "reason": "ECONOMIC_EVENT_BLACKOUT"})
                continue
            bar = bar_maps[signal.symbol].get(current_date)
            if market_entry:
                if bar is None:
                    rejected.append({"signal_id": signal.signal_id, "reason": "NO_BAR"})
                    continue
            elif bar is None or bar.low > signal.limit_price:
                rejected.append({"signal_id": signal.signal_id, "reason": "LIMIT_NOT_FILLED"})
                continue
            prior = [
                item for item in bars_by_symbol[signal.symbol]
                if item.session_date <= signal.generated_after_session
            ]
            atr = average_true_range(tuple(
                OHLCBar(item.session_date, item.high, item.low, item.close) for item in prior
            ), period=config.atr_period)
            if atr is None or atr <= 0:
                rejected.append({"signal_id": signal.signal_id, "reason": "ATR_UNAVAILABLE"})
                continue
            base_fill = bar.open if market_entry else min(bar.open, signal.limit_price)
            fill_price = base_fill * (Decimal("1") + config.slippage_bps / Decimal("10000"))
            if not market_entry and not config.entry_slippage_on_clamped_limit:
                fill_price = min(signal.limit_price, fill_price)
            if not market_entry or fill_price - atr * config.initial_stop_multiple > 0:
                # Any other invalid level (a bad multiple, say) still raises: the configuration
                # refuses non-positive multiples, so reaching it here is a defect, not a signal to skip.
                # A limit entry keeps its legacy behaviour: a non-positive ATR stop raises here too.
                stop, target = atr_risk_levels(
                    entry_price=fill_price, atr=atr, stop_multiple=config.initial_stop_multiple,
                    target_multiple=config.initial_target_multiple,
                )
            else:
                # A next_open entry that gapped down far enough for the ATR stop to reach zero. A strategy
                # stop replaces that stop below, so the entry stands with one; without one it is rejected
                # rather than ending the whole run.
                if signal.initial_stop_reference is None:
                    rejected.append({"signal_id": signal.signal_id, "reason": "INVALID_ATR_RISK_LEVELS"})
                    continue
                stop = signal.initial_stop_reference
                target = fill_price + atr * config.initial_target_multiple
            # Milestone 24 Part C3: a strategy-specific exit always wins over
            # the engine's generic ATR default — silently substituting the
            # global default would erase the reason the strategy chose that
            # level in the first place. Invalid values reject the signal
            # rather than being coerced into something fillable.
            if signal.initial_stop_reference is not None:
                if signal.initial_stop_reference >= fill_price:
                    rejected.append({"signal_id": signal.signal_id, "reason": "INVALID_STRATEGY_STOP"})
                    continue
                stop = signal.initial_stop_reference
            if not config.use_target:
                target_level = None  # opt-in: no target is set, whatever the signal or ATR default would say
            elif signal.target_reference is not None:
                if signal.target_reference <= fill_price:
                    rejected.append({"signal_id": signal.signal_id, "reason": "INVALID_STRATEGY_TARGET"})
                    continue
                target_level = signal.target_reference
            else:
                target_level = target
            sizing_equity = open_equity if market_entry else pre_entry_equity
            available_cash = cash - intraday_cash if market_entry else cash
            risk_qty = (sizing_equity * config.risk_fraction / (fill_price - stop)).to_integral_value(rounding=ROUND_FLOOR)
            cash_qty = ((available_cash - config.fee_per_order) / fill_price).to_integral_value(rounding=ROUND_FLOOR)
            quantity = min(signal.quantity_hint, risk_qty, cash_qty)
            if config.max_symbol_equity_fraction is not None:
                notional_qty = (
                    sizing_equity * config.max_symbol_equity_fraction / fill_price
                ).to_integral_value(rounding=ROUND_FLOOR)
                quantity = min(quantity, notional_qty)
            if quantity <= 0:
                rejected.append({"signal_id": signal.signal_id, "reason": "ZERO_SHARES_AT_RISK_CAP"})
                continue
            cost = quantity * fill_price + config.fee_per_order
            cash -= cost
            order_id = f"bt-order-{signal.signal_id}"
            fill_id = _fill_id(order_id, "BUY", current_date, quantity)
            fills.append(BacktestFill(
                fill_id=fill_id, order_id=order_id,
                symbol=signal.symbol, side="BUY", quantity=quantity, fill_price=fill_price,
                fees=config.fee_per_order, slippage=(fill_price - base_fill) * quantity,
                market_date=current_date, fill_sequence=len(fills) + 1, position_id=fill_id,
            ))
            position = positions[signal.symbol] = _Position(
                position_id=fill_id, symbol=signal.symbol, quantity=quantity, original_quantity=quantity,
                entry_price=fill_price, entry_date=current_date,
                entry_session_index=session_index[current_date], entry_atr=atr,
                stop=stop, target=target_level, highest=fill_price,
                maximum_holding_sessions=signal.maximum_holding_sessions or config.maximum_holding_market_days,
                signal_exit=signal.signal_exit,
            )
            if market_entry:
                # Bought at the open, the position holds the rest of this bar: its stop can trigger this
                # session. A stop at or above the open is marketable at once and sells at the open.
                if bar.low <= position.stop:
                    reason = "STOP_GAP" if bar.open <= position.stop else "HARD_OR_TRAILING_STOP"
                    sell_intraday(
                        position, position.quantity, min(position.stop, bar.open), reason, reason, bar, current_date,
                    )
                    continue
                hold_through_bar(signal.symbol, position, bar, current_date)
            # The entry session's close is the first close the new position is held through.
            elif signal.signal_exit is not None and rule_holds_on(signal.signal_exit, signal.symbol, current_date):
                position.signal_exit_pending = True

        equity, unrealized = mark_equity(current_date)
        peak_equity = max(peak_equity, equity)
        drawdown = (equity - peak_equity) / peak_equity
        daily_states.append(BacktestDailyState(
            market_date=current_date, cash=cash, equity=equity, realized_pnl=realized,
            unrealized_pnl=unrealized, drawdown_fraction=drawdown,
        ))
        for symbol, bar_map in bar_maps.items():
            if current_date in bar_map:
                previous_closes[symbol] = bar_map[current_date].close

    benchmark_return = None
    if config.benchmark_symbol:
        benchmark = [
            bar for bar in bars_by_symbol.get(config.benchmark_symbol, ()) if bar.session_date >= config.start_date
        ]
        if not benchmark:
            raise BacktestError("benchmark dataset is unavailable")
        benchmark_return = (benchmark[-1].close - benchmark[0].close) / benchmark[0].close
    report = build_report(
        initial_cash=config.initial_cash, daily_states=tuple(daily_states), fills=tuple(fills),
        rejected_entries=tuple(rejected), benchmark_return=benchmark_return,
        unresolved_count=len(unresolved),
    )
    report.update({
        "start_date": config.start_date.isoformat(), "end_date": config.end_date.isoformat(),
        "symbols": list(config.symbols), "ambiguity_policy": config.ambiguity_policy,
        "configuration_hash": config_hash, "code_version": BACKTEST_CODE_VERSION,
    })
    if run_context is not None:
        report["run_context"] = run_context
    if latched_session is not None:
        report["drawdown_latched_session"] = latched_session.isoformat()
    result = BacktestResult(
        backtest_run_id=run_id, configuration_hash=config_hash,
        daily_states=tuple(daily_states), fills=tuple(fills), rejected_entries=tuple(rejected),
        metrics=report, unresolved_evaluations=tuple(unresolved),
        drawdown_breach_sessions=tuple(breach_sessions), drawdown_latched_session=latched_session,
    )
    if conn is not None:
        _persist_result(
            conn, result, config, input_hash=input_hash, signal_set_hash=signal_set_hash,
            strategy_id=strategy_id, strategy_version=strategy_version,
            strategy_config_hash=strategy_config_hash,
        )
    return result


def _persist_result(
    conn, result: BacktestResult, config: BacktestConfiguration, *, input_hash: str, signal_set_hash: str,
    strategy_id: str | None, strategy_version: str | None, strategy_config_hash: str | None,
) -> None:
    import json
    from ..storage.transactions import transaction

    def encode(value):
        if isinstance(value, Decimal):
            return str(value)
        raise TypeError(type(value).__name__)

    created_at = datetime.combine(config.end_date, time(23, 59, 59), tzinfo=timezone.utc).isoformat()
    ending = result.daily_states[-1].equity if result.daily_states else config.initial_cash
    with transaction(conn):
        existing = conn.execute(
            "SELECT input_hash FROM backtest_runs WHERE backtest_run_id = ?", (result.backtest_run_id,),
        ).fetchone()
        if existing is not None and existing[0] is not None and existing[0] != input_hash:
            # Milestone 24 Part C1: a run ID collision with a different input
            # hash means two distinct signal sets or configurations hashed
            # to the same ID (or a hashing bug) — never silently overwrite
            # or keep whichever was inserted first.
            raise BacktestError(
                f"backtest_run_id {result.backtest_run_id!r} already exists with a different input hash"
            )
        if existing is not None:
            return  # idempotent replay of the identical run — nothing new to persist
        conn.execute(
            "INSERT INTO backtest_runs "
            "(backtest_run_id, started_at, start_date, end_date, symbols_json, initial_cash, ending_equity, "
            "configuration_hash, code_version, ambiguity_policy, status, report_json, created_at, "
            "input_hash, signal_set_hash, strategy_id, strategy_version, strategy_config_hash) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'COMPLETED', ?, ?, ?, ?, ?, ?, ?)",
            (result.backtest_run_id, created_at, config.start_date.isoformat(), config.end_date.isoformat(),
             json.dumps(list(config.symbols)), str(config.initial_cash), str(ending), result.configuration_hash,
             BACKTEST_CODE_VERSION, config.ambiguity_policy,
             json.dumps(result.metrics, sort_keys=True, default=encode), created_at,
             input_hash, signal_set_hash, strategy_id, strategy_version, strategy_config_hash),
        )
        for state in result.daily_states:
            conn.execute(
                "INSERT OR IGNORE INTO backtest_daily_states "
                "(backtest_run_id, market_date, cash, equity, realized_pnl, unrealized_pnl, drawdown_fraction, state_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (result.backtest_run_id, state.market_date.isoformat(), str(state.cash), str(state.equity),
                 str(state.realized_pnl), str(state.unrealized_pnl), str(state.drawdown_fraction),
                 json.dumps(state.__dict__, sort_keys=True, default=lambda value: value.isoformat() if hasattr(value, "isoformat") else str(value))),
            )
        for fill in result.fills:
            conn.execute(
                "INSERT OR IGNORE INTO backtest_fills "
                "(backtest_run_id, fill_id, order_id, symbol, side, quantity, fill_price, fees, slippage, "
                "market_date, exit_reason, fill_sequence, position_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (result.backtest_run_id, fill.fill_id, fill.order_id, fill.symbol, fill.side,
                 str(fill.quantity), str(fill.fill_price), str(fill.fees), str(fill.slippage),
                 fill.market_date.isoformat(), fill.exit_reason, fill.fill_sequence, fill.position_id),
            )
        conn.execute(
            "INSERT OR IGNORE INTO backtest_metrics (backtest_run_id, metrics_json, created_at) VALUES (?, ?, ?)",
            (result.backtest_run_id, json.dumps(result.metrics, sort_keys=True, default=encode), created_at),
        )

"""Stage 5 local simulated paper cycle for strategy signals (docs/paper-testing-plan.md Phase 3).

One closed session, in this order:

1. the existing paper lifecycle runs against snapshot prices: pending entries
   from earlier sessions are filled or expired, open positions are exited by
   their signal's own stop, target and holding period, and each book is
   snapshotted, reconciled and checked against the daily-loss and drawdown
   breakers;
2. the session's stored ELIGIBLE signals go through the strategy bridge and the
   unchanged risk and intent code, creating pending intents that the next
   session's lifecycle will fill.

Local simulated only. No broker, scheduler or model is involved, and the
BASELINE book is the only book a strategy can reach.

A paper-capable research strategy has a dedicated book (its own paper-books
config and database) and runs this cycle with a `DedicatedBook`. The generic
cycle never reads its signals and refuses its book; the dedicated cycle reads
only its signals and refuses a book holding anything else.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

from ..backtesting.models import BacktestError
from ..backtesting.strategy_backtest_runner import DATA_SOURCES, acquire_snapshot
from ..evaluation.market_calendar import regular_session_close
from ..paper_books import lifecycle, reconciliation, strategy_bridge
from ..paper_books.config import PaperBooksConfiguration
from ..paper_books.strategy_exits import StrategyExitCosts
from ..research import experiment_policy as ep
from ..shadow import pause as pause_mod
from ..paper_books.models import ORDER_SIDE_BUY
from ..storage import paper_books_repositories as pb_repo
from ..storage.strategy_bridge_repositories import get_strategy_link
from ..strategies.config import ACTIVATION_STAGES, load_strategy_config
from ..strategies.controls import PAPER_CAPABLE_RESEARCH_IDS
from .price_provider import SnapshotPriceProvider

MINIMUM_ACTIVATION_STAGE = "STAGE_5_LOCAL_PAPER_BOOK"

CAVEATS = (
    "Local simulated paper book only; no order reaches any broker. Not financial advice.",
    "Entries fill on a later session at a simulated price near that session's close, which is not the shadow "
    "tracker's next-session limit fill; compare the two before trusting either.",
    "A signal without its own target uses the paper book's generic profit target, where the backtest engine "
    "uses an ATR-based one.",
)


@dataclass(frozen=True)
class DedicatedBook:
    """One research strategy that owns the whole paper book the cycle runs on.

    Only its signals recorded under `configuration_hash` are read, `rank` puts them in the strategy's own
    order, a symbol gets one entry at a time, an operator resume re-arms the drawdown breaker, and
    `exit_costs` prices the lifecycle's backtest-matched exits."""

    strategy_id: str
    configuration_hash: str
    rank: Callable[[list], list]
    exit_costs: StrategyExitCosts


def _unprocessed_rows(conn, *, session: date, strategy_id: str | None) -> list:
    params: list = [session.isoformat()]
    if strategy_id is not None:
        clause, params = " AND strategy_id = ?", [*params, strategy_id]
    else:
        clause = f" AND strategy_id NOT IN ({', '.join('?' for _ in PAPER_CAPABLE_RESEARCH_IDS)})"
        params = [*params, *PAPER_CAPABLE_RESEARCH_IDS]
    return conn.execute(
        "SELECT * FROM strategy_signals WHERE status = 'ELIGIBLE' AND session_date = ?"
        f"{clause} ORDER BY strategy_id, symbol, strategy_evaluation_id",
        params,
    ).fetchall()


def _require_book_ownership(conn, *, cfg: PaperBooksConfiguration, book_id: str, dedicated: DedicatedBook | None) -> None:
    """Fail closed before the lifecycle runs: it manages every position in the book under `cfg`, so a
    dedicated book and the shared one must never be processed by each other's cycle."""
    if dedicated is None:
        marks = ", ".join("?" for _ in PAPER_CAPABLE_RESEARCH_IDS)
        found = conn.execute(
            f"SELECT strategy_id FROM paper_book_strategy_links WHERE book_id = ? AND strategy_id IN ({marks}) LIMIT 1",
            (book_id, *PAPER_CAPABLE_RESEARCH_IDS),
        ).fetchone()
        if found is not None:
            raise BacktestError(
                f"book {book_id!r} in this database holds {found['strategy_id']} entries; that strategy has its "
                "own paper book and cycle, and this cycle will not process it"
            )
        return
    refusal = f"this database's {book_id!r} book is not the dedicated {dedicated.strategy_id} book"
    book = pb_repo.load_book(conn, book_id)
    if book is None:
        return
    configured = cfg.book(book_id).starting_cash_usd
    if book.starting_cash_usd != configured:
        raise BacktestError(f"{refusal}: it was opened with {book.starting_cash_usd}, not the configured {configured}")
    for order in pb_repo.list_order_intents(conn, book_id):
        if order["side"] != ORDER_SIDE_BUY:
            continue
        link = get_strategy_link(conn, book_id, order["paper_order_intent_id"])
        if link is None or link.strategy_id != dedicated.strategy_id:
            raise BacktestError(f"{refusal}: it holds an entry for {order['symbol']} from another source")


def _book_symbols(conn, book_id: str) -> set[str]:
    held = {p["symbol"] for p in pb_repo.list_positions(conn, book_id, open_only=True)}
    pending = {o["symbol"] for o in pb_repo.list_order_intents(conn, book_id) if o["status"] == "PENDING_SUBMISSION"}
    return held | pending


def _entry_block_reasons(lifecycle_result, book_id: str) -> tuple[str, ...]:
    reasons = [f"lifecycle failure: {reason}" for reason in lifecycle_result.failure_reasons]
    if book_id not in lifecycle_result.books_processed:
        reasons.append(f"book {book_id!r} was not fully processed by the lifecycle")
    status = lifecycle_result.reconciliation_statuses.get(book_id)
    if status != reconciliation.STATUS_MATCHED:
        reasons.append(f"book {book_id!r} reconciliation status is {status!r}, not {reconciliation.STATUS_MATCHED}")
    return tuple(reasons)


def _require_chronological(conn, *, book_id: str, close: datetime, as_of: date) -> None:
    """The cycle mutates one live book, so a session earlier than work the book already holds would be
    processed against future state: a later signal's pending entry could fill at the earlier session's price,
    with a fill timestamp that predates its own signal. Re-running the latest session is allowed; going back is not.
    Only lifecycle runs and orders belonging to this book count; another book's later work does not."""
    def _utc(value) -> datetime:
        parsed = value if isinstance(value, datetime) else datetime.fromisoformat(value)
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)

    def _touched(run: dict) -> bool:
        # Lifecycle runs are global, but each only mutates the books it processed. A book that failed part-way
        # may already have been mutated, so a failure naming the book counts as touching it (fail closed).
        return book_id in run["books_processed"] or any(f"book {book_id!r}" in r for r in run["failure_reasons"])

    seen = [_utc(run["as_of"]) for run in pb_repo.list_lifecycle_runs(conn) if _touched(run)]
    seen +=[_utc(order["created_at"]) for order in pb_repo.list_order_intents(conn, book_id)]
    latest = max(seen, default=None)
    if latest is not None and latest > close:
        raise BacktestError(
            f"session {as_of} is earlier than work already recorded for book {book_id!r} (latest {latest.isoformat()}); "
            "the paper cycle only moves forward, because an earlier session would be processed against future state"
        )


def run_strategy_paper_cycle(
    *, as_of: date, data_source: str, snapshot_path: Path | str | None, conn, cfg: PaperBooksConfiguration,
    strategy_id: str | None = None, experiment_policy: str = ep.BASELINE_ONLY, adjustment: str = "split",
    strategy_config_path: Path | str | None = None, env: Mapping[str, str] | None = None,
    now: datetime | None = None, dedicated: DedicatedBook | None = None, feed: str = "iex",
) -> dict:
    if data_source not in DATA_SOURCES:
        raise BacktestError(f"unknown data source {data_source!r}; expected one of {DATA_SOURCES}")
    if dedicated is None and strategy_id in PAPER_CAPABLE_RESEARCH_IDS:
        raise BacktestError(f"strategy {strategy_id!r} has its own paper book and cycle; use that command")
    strategy_config = load_strategy_config(strategy_config_path)
    if ACTIVATION_STAGES.index(strategy_config.activation_stage) < ACTIVATION_STAGES.index(MINIMUM_ACTIVATION_STAGE):
        raise BacktestError(
            f"activation_stage is {strategy_config.activation_stage}; the paper cycle needs {MINIMUM_ACTIVATION_STAGE} "
            "or later. Only the operator moves the stage, by a reviewed change to config/strategies.yaml."
        )
    clock_now = now or datetime.now(timezone.utc)
    try:
        close = regular_session_close(as_of)
    except Exception as exc:
        raise BacktestError(f"{as_of} is not a trading session: {exc}") from exc
    if close > clock_now:
        raise BacktestError(f"session {as_of} has not closed yet (closes {close.isoformat()})")
    state = pause_mod.current_state(conn)
    if state.state != pause_mod.STATE_ACTIVE:
        raise BacktestError(f"shadow pause state is {state.state} ({state.reason}); the paper cycle fails closed")

    # Validate the whole configuration before anything is fetched or written: the lifecycle below touches
    # every enabled book and can enqueue external submissions, so it must not start on a config the entry
    # step would reject.
    book_id = strategy_bridge.validate_strategy_cycle_config(
        cfg, experiment_policy, strategy_ids=(dedicated.strategy_id,) if dedicated is not None else None,
    )
    _require_book_ownership(conn, cfg=cfg, book_id=book_id, dedicated=dedicated)
    _require_chronological(conn, book_id=book_id, close=close, as_of=as_of)
    controls = strategy_config.controls
    other_configurations = 0
    if dedicated is None:
        rows = _unprocessed_rows(conn, session=as_of, strategy_id=strategy_id)
    else:
        controls = {dedicated.strategy_id: strategy_config.research_controls_for(dedicated.strategy_id)}
        recorded = _unprocessed_rows(conn, session=as_of, strategy_id=dedicated.strategy_id)
        rows = [row for row in recorded if row["configuration_hash"] == dedicated.configuration_hash]
        other_configurations = len(recorded) - len(rows)
    rebases = dedicated is not None
    symbols = tuple(sorted({row["symbol"] for row in rows} | _book_symbols(conn, book_id)))
    snapshot = None
    price_provider = None
    if symbols:
        snapshot = acquire_snapshot(
            data_source=data_source, snapshot_path=snapshot_path, symbols=symbols, start=as_of, end=as_of,
            adjustment=adjustment, env=env, now=clock_now, feed=feed,
        )
        price_provider = SnapshotPriceProvider(snapshot)

    clock = lambda: close  # noqa: E731  every timestamp is the session close, never wall-clock time
    lifecycle_result = lifecycle.run_paper_book_lifecycle(
        conn, as_of=close, paper_books_config=cfg, price_provider=price_provider, clock=clock,
        resume_rebases_drawdown_peak=rebases,
        strategy_exit_costs=None if dedicated is None else dedicated.exit_costs,
    )
    # Lifecycle-before-entry is a safety boundary: new exposure is only created on top of a lifecycle
    # that processed, persisted and reconciled the BASELINE book without any failure.
    blocked_reasons = _entry_block_reasons(lifecycle_result, book_id)
    # Ranked only now, after the lifecycle: a signal row that cannot be read must not stop the exits.
    outcomes = [] if blocked_reasons else strategy_bridge.create_strategy_entry_intents(
        conn, strategy_rows=rows if dedicated is None else dedicated.rank(rows), as_of=close, cfg=cfg, price_provider=price_provider, clock=clock,
        experiment_policy=experiment_policy, controls=controls, preserve_row_order=dedicated is not None,
        one_entry_per_symbol=dedicated is not None, resume_rebases_drawdown_peak=rebases,
    )
    counts: dict[str, int] = {}
    for item in outcomes:
        counts[item.outcome] = counts.get(item.outcome, 0) + 1
    report = {
        "as_of": as_of.isoformat(), "activation_stage": strategy_config.activation_stage, "book_id": book_id,
        "experiment_policy": experiment_policy,
        "data": None if snapshot is None else {
            "provider": snapshot.provider, "price_adjustment": snapshot.adjustment, "snapshot_hash": snapshot.content_hash,
        },
        "lifecycle": {
            "lifecycle_run_id": lifecycle_result.lifecycle_run_id,
            "pending_orders_filled": lifecycle_result.pending_orders_filled,
            "pending_orders_expired": lifecycle_result.pending_orders_expired,
            "exit_decisions": list(lifecycle_result.exit_decisions),
            "exit_orders_created": lifecycle_result.exit_orders_created,
            "exit_orders_filled": lifecycle_result.exit_orders_filled,
            "reconciliation_statuses": dict(lifecycle_result.reconciliation_statuses),
            "failure_reasons": list(lifecycle_result.failure_reasons),
        },
        "entries": {
            "signals": len(rows), "blocked": bool(blocked_reasons), "blocked_reasons": list(blocked_reasons),
            "outcome_counts": dict(sorted(counts.items())),
            "outcomes": [
                {"symbol": o.symbol, "strategy_id": o.strategy_id, "strategy_signal_id": o.strategy_signal_id,
                 "outcome": o.outcome, "reasons": list(o.reasons), "risk_decision_id": o.risk_decision_id,
                 "paper_order_intent_id": o.paper_order_intent_id,
                 "strategy_controls_hash": o.strategy_controls_hash}
                for o in outcomes
            ],
        },
        "caveats": list(CAVEATS),
    }
    if dedicated is not None:
        report["entries"]["signals_from_other_configurations"] = other_configurations
    if blocked_reasons:
        # A top-level error makes the CLI exit non-zero while the report still shows what the lifecycle did.
        report["error"] = "no entry intents were created: " + "; ".join(blocked_reasons)
    return report

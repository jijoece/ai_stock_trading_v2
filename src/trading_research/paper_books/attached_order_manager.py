"""Broker-held GTC stop order manager for the volatile_swing paper book on
Alpaca PAPER (docs/volatile-swing-plan.md Step 6B.2, amendment A1; ADR 0010
A4/A5; docs/alpaca-capability/README.md A2-A4).

Disabled by default. It sits beside (not inside) the manual
preview/submit flow in `external_broker.py` and reuses that module's order
leases, append-only order events and state machine, daily-notional
reservations, account fingerprint checks, reconciliation baseline,
critical-reconciliation entry block and UNKNOWN_REQUIRES_RECONCILIATION
handling. Duplicates are prevented by deterministic client order ids, a
lookup before any repeat, and the runtime's idempotent submit; an ambiguous
outcome is resolved by lookup, never by resubmission. (external_broker's
recent-order scan is not reused: the v2 recent-order listing cannot yet
represent attached orders.) It speaks paper-runtime.v3 through an
`AttachedOrderRuntimeClient`-shaped runtime; credentials and SDKs stay in the
isolated child.

What it does
------------
* **Gate** (`evaluate_attached_order_gate`): every broker action needs the
  `external_broker.attached_orders` section enabled, external submission on
  for this one book, a current recurring-scheduler activation, `volatile_swing`
  at mode `paper` and stage >= STAGE_6_SUPERVISED_ALPACA_PAPER, and the
  operator-recorded overnight GTC evidence file. Anything missing refuses with
  every reason. Live is never possible: the runtime client is paper only.
  `LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE` is a code-level kill: False closes the
  gate whatever the configuration says.
* **Entries** (`submit_attached_entry`): before 09:30 ET on the entry session,
  one OTO GTC order per approved intent: a LIMIT BUY at the signal's limit
  (rounded down to the tick) carrying a stop-market SELL leg at the signal's
  stop (rounded up: never looser). One share per entry by default. New
  entries are refused while the kill switch, a book pause (daily loss,
  drawdown), a shadow safety pause, a critical alert or a critical
  reconciliation is active.
* **Management** (`manage_attached_orders`): per tracked entry, refresh the
  broker tree, cancel an entry not filled by the end of its validity window,
  check stop coverage after every fill (uncovered shares -> one corrective
  SELL of at most the uncovered quantity, regular session only, once per
  incident per ADR 0010 A5; if it ends without clearing the gap it is never
  replaced automatically, the incident stays open for the operator, and new
  entries halt until reconciliation passes), keep an exit in progress moving,
  and re-place a resting stop before the broker's GTC age limit (at the same
  level; a replacement never loosens).
* **Exits** (`request_attached_exit`, A4 option 2): cancel the stop, confirm
  the cancel, SELL at most the held quantity, confirm the fill; on a reject or
  no fill within the configured window, re-place the stop at its previous
  level and raise a critical alert.
* **Reconciliation** (`reconcile_attached_orders`, Step 6B.3): leg-aware.
  Reads stop legs through their parents, checks every held share is
  covered by a working stop and every symbol's broker position equals the
  tracked entries' holdings, cancels orphan orders of closed and reconciled
  positions, and records each mismatch as a critical reconciliation (new
  entries halt) until a later pass finds the scope consistent.
* **Fills** (`record_broker_fills`): every broker fill of an entry's orders
  is appended to `paper_external_broker_fills` for the D19 soak report
  (`forward_testing/volatile_swing_soak.py`) and, in the same write, applied
  to the local book ledger (positions, cash, the entry's reservation).
* **Exit pass** (`run_attached_exits`): the lifecycle's signal, time and
  manual exit decisions for a broker-held position become A4 option 2 exits,
  one attempt per decision. Stop exits are the broker stop's own.
* **Operator passes** (`run_attached_pass`, CLI `volatile-swing-attached`):
  submit, exits, manage, reconcile.

Nothing here cancels a resting stop except an explicit exit or the cleanup
of an orphan stop whose entry holds no shares; the kill switch
and the daily-loss/drawdown pauses only block new entries. Every order field
comes from the persisted intent, its strategy link and broker reads; nothing
comes from model output (no model import anywhere in this path). Research and
paper-trading tooling only; not financial advice.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Protocol, cast
from zoneinfo import ZoneInfo

from ..evaluation.market_calendar import (
    MarketCalendarError,
    add_trading_days,
    is_market_open,
    is_trading_day,
    next_trading_session,
    regular_session_close,
    regular_session_open,
)
from ..shadow.alerts import ALERT_TYPE_RECONCILIATION_MISMATCH, SEVERITY_CRITICAL, OperationalAlert, raise_alert
from ..storage import paper_books_repositories as repo
from ..storage.strategy_bridge_repositories import get_strategy_link
from ..strategies.config import ACTIVATION_STAGES, StrategyConfig
from . import cash_ledger, positions, safety_pause
from . import external_broker as eb
from .config import ATTACHED_ORDERS_STRATEGY_ID, PaperBooksConfiguration
from .models import APPROVED_RISK_DECISIONS, ATTACHED_LEDGER_FILL_RULE_VERSION, BOOK_STATUS_ACTIVE
from .recurring_scheduler import current_activation_state

ATTACHED_POLICY_VERSION = "volatile-swing-attached-alpaca-paper-v1"
STRATEGY_ID = ATTACHED_ORDERS_STRATEGY_ID  # "volatile_swing"
MINIMUM_STAGE = "STAGE_6_SUPERVISED_ALPACA_PAPER"
EVIDENCE_SCHEMA = "volatile-swing-overnight-gtc-evidence.v1"
MARKET_TZ = ZoneInfo("America/New_York")

# Stage 6 prerequisite, now met: `record_broker_fills` applies every broker fill
# to the local book's positions, cash and reservations (`_apply_fill_to_ledger`),
# the lifecycle sees broker-held positions and leaves their exits to
# `run_attached_exits`, and the drawdown breaker values the ledger. A code
# constant, not configuration: setting it back to False closes the gate for
# every broker action whatever the configuration says.
LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE = True

EXIT_REASONS = ("SIGNAL_EXIT", "TIME_STOP", "OPERATOR_EXIT")

# Critical reconciliation statuses this manager records. Any of them, as the
# latest reconciliation of its scope, blocks new entries through
# `external_broker._safety_checks` until `reconcile_attached_orders` passes.
STATUS_COVERAGE_GAP = "STOP_COVERAGE_GAP"
STATUS_EXIT_FAILED = "EXIT_FAILED_STOP_REPLACED"
STATUS_STOP_UNPROTECTED = "STOP_REPLACEMENT_FAILED"
STATUS_ENTRY_REJECTED = "ATTACHED_ENTRY_REJECTED"
STATUS_MANAGER_FAULT = "ATTACHED_ORDER_MANAGER_FAULT"
STATUS_RECONCILED = "ATTACHED_ORDERS_RECONCILED"
# Leg-aware reconciliation (Step 6B.3): a working order left for an entry
# that holds nothing, or stops exceeding the held shares.
STATUS_ORPHAN_ORDER = "ORPHAN_ORDER_OPEN"
# Non-critical audit row: orphans of a closed, reconciled position cancelled.
STATUS_ORPHANS_CANCELLED = "ATTACHED_ORPHANS_CANCELLED"
# A broker fill whose execution time the order no longer shows (it ended unfilled or partly filled without a
# broker `filled_at`): not recorded, so the soak report never dates it to the wrong session.
STATUS_FILL_TIME_UNRECOVERABLE = "FILL_TIME_UNRECOVERABLE"
# An exit SELL whose submission outcome is unknown: the stop is not re-placed while it may still be working.
STATUS_EXIT_OUTCOME_UNKNOWN = "EXIT_OUTCOME_UNKNOWN"
# A broker fill the local book ledger cannot take (a SELL of shares the ledger never saw bought): not recorded,
# so the ledger never goes short; the operator reconciles it.
STATUS_LEDGER_MISMATCH = "LEDGER_POSITION_MISMATCH"
ATTACHED_CRITICAL_STATUSES = frozenset({
    STATUS_COVERAGE_GAP, STATUS_EXIT_FAILED, STATUS_STOP_UNPROTECTED, STATUS_ENTRY_REJECTED,
    STATUS_MANAGER_FAULT, STATUS_ORPHAN_ORDER, STATUS_FILL_TIME_UNRECOVERABLE, STATUS_EXIT_OUTCOME_UNKNOWN,
    STATUS_LEDGER_MISMATCH, "AMBIGUOUS_SUBMISSION", "ORDER_MISSING_AT_BROKER", "BROKER_ORDER_MISMATCH",
    "BROKER_ORDER_DUPLICATE", "POSITION_MISMATCH",
})

# Exact Alpaca states (see `runtime/client/attached_client.py`).
_WORKING = frozenset({
    "new", "accepted", "pending_new", "accepted_for_bidding", "partially_filled", "pending_replace", "calculated",
})
_TERMINAL = frozenset({"filled", "canceled", "expired", "rejected", "replaced", "done_for_day", "stopped", "suspended"})
# Still able to fill: a `pending_cancel` order does not cover (it is going away) but may yet execute, so nothing
# that competes for the same shares is placed beside it until the broker confirms it terminal.
_LIVE = _WORKING | {"pending_cancel"}
_STATE_FROM_BROKER = {
    "new": eb.STATE_SUBMITTED, "accepted": eb.STATE_SUBMITTED, "pending_new": eb.STATE_SUBMITTED,
    "accepted_for_bidding": eb.STATE_SUBMITTED, "calculated": eb.STATE_SUBMITTED, "held": eb.STATE_SUBMITTED,
    "pending_replace": eb.STATE_SUBMITTED, "partially_filled": eb.STATE_PARTIALLY_FILLED,
    "filled": eb.STATE_FILLED, "pending_cancel": eb.STATE_CANCEL_REQUESTED, "canceled": eb.STATE_CANCELLED,
    "done_for_day": eb.STATE_EXPIRED, "expired": eb.STATE_EXPIRED, "rejected": eb.STATE_REJECTED,
    "stopped": eb.STATE_CANCELLED, "suspended": eb.STATE_CANCELLED,
}
_DEFINITIVE_REJECT = "BROKER_REJECTED"
# ADR 0010 A5: an automatic corrective exit runs "once per incident". Raising this needs an ADR amendment.
_MAX_CORRECTIVE_ATTEMPTS = 1


class AttachedOrderRuntime(Protocol):
    def account_check(self, book_id: str) -> dict: ...
    def get_external_positions(self, book_id: str) -> dict: ...
    def submit_oto_order(self, payload: dict) -> dict: ...
    def get_order_with_legs(
        self, book_id: str, *, client_order_id: str | None = None, broker_order_id: str | None = None,
    ) -> dict | None: ...
    def cancel_attached_order(self, book_id: str, broker_order_id: str, account_fingerprint: str) -> dict: ...
    def replace_stop_order(self, payload: dict) -> dict: ...
    def submit_exit_order(self, payload: dict) -> dict: ...


# ---------------------------------------------------------------------------
# Gate
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class GateResult:
    allowed: bool
    reasons: tuple[str, ...]
    evidence: dict | None = None


def _evidence_time(value: object, name: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO 8601 timestamp")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def load_overnight_gtc_evidence(path: Path) -> dict:
    """Validate the operator-recorded overnight GTC check (written by the 06g
    tooling, never by this module). It must show, on Alpaca paper, a filled
    OTO entry whose GTC stop leg was still working on a later session than
    the one it was placed in. Raises ValueError with the reason."""
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"overnight GTC evidence file {path} does not exist (the operator has not recorded it)")
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"overnight GTC evidence file {path} is unreadable: {exc}") from exc
    if not isinstance(record, dict) or record.get("schema") != EVIDENCE_SCHEMA:
        raise ValueError(f"overnight GTC evidence must have schema {EVIDENCE_SCHEMA!r}")
    if record.get("environment") != "alpaca_paper":
        raise ValueError("overnight GTC evidence must come from alpaca_paper")
    if record.get("result") != "SURVIVED":
        raise ValueError("overnight GTC evidence does not record result SURVIVED")
    for name in ("account_fingerprint", "parent_broker_order_id", "parent_client_order_id",
                 "stop_leg_broker_order_id", "operator"):
        if not isinstance(record.get(name), str) or not record[name].strip():
            raise ValueError(f"overnight GTC evidence lacks {name}")
    if not record["account_fingerprint"].startswith("acct_"):
        raise ValueError("overnight GTC evidence account_fingerprint is not a runtime account fingerprint")
    placed_at = _evidence_time(record.get("placed_at"), "placed_at")
    observed_at = _evidence_time(record.get("observed_at"), "observed_at")
    placed_session = date.fromisoformat(str(record.get("placed_session")))
    observed_session = date.fromisoformat(str(record.get("observed_session")))
    # Each declared session must be the New York date of its own timestamp (as
    # the 06g producer writes it), so a record cannot declare a later session
    # while its observation actually happened on the placement session's evening.
    if _session_of(placed_at) != placed_session:
        raise ValueError("overnight GTC evidence placed_at does not fall on placed_session (New York date)")
    if _session_of(observed_at) != observed_session:
        raise ValueError("overnight GTC evidence observed_at does not fall on observed_session (New York date)")
    if observed_session <= placed_session or observed_at <= placed_at:
        raise ValueError("overnight GTC evidence must be observed on a later session than it was placed")
    try:
        sessions_ok = is_trading_day(placed_session) and is_trading_day(observed_session)
        placement_close = regular_session_close(placed_session).astimezone(timezone.utc)
    except MarketCalendarError as exc:
        raise ValueError(f"overnight GTC evidence sessions cannot be resolved: {exc}") from exc
    if not sessions_ok:
        raise ValueError("overnight GTC evidence placed_session and observed_session must be trading sessions")
    if observed_at < placement_close:
        raise ValueError("overnight GTC evidence was observed before the placement session closed")
    if record.get("observed_parent_state") != "filled":
        raise ValueError("overnight GTC evidence must show the OTO entry filled (an active, not held, stop leg)")
    if record.get("observed_stop_leg_state") not in _WORKING:
        raise ValueError("overnight GTC evidence must show the stop leg still working after the close")
    if record.get("observed_stop_leg_time_in_force") != "GTC":
        raise ValueError("overnight GTC evidence must show a GTC stop leg")
    return record


def evaluate_attached_order_gate(
    conn: sqlite3.Connection, *, config: PaperBooksConfiguration, strategy_config: StrategyConfig,
    book_id: str, repo_root: Path,
) -> GateResult:
    reasons: list[str] = []
    attached = config.external_broker.attached_orders
    external = config.external_broker
    if not LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE:
        reasons.append(
            "broker fills are not yet applied to the local paper-book ledger "
            "(positions, cash, exits, drawdown breaker); stage 6 is blocked until that bridge lands"
        )
    if not attached.enabled:
        reasons.append("external_broker.attached_orders.enabled is false (disabled by default)")
    if not config.enabled or not config.is_book_enabled(book_id):
        reasons.append(f"paper book {book_id} is not enabled")
    if not external.enabled or book_id not in external.enabled_book_ids:
        reasons.append(f"external_broker is not enabled for book {book_id}")
    if not external.allow_order_submission:
        reasons.append("external_broker.allow_order_submission is false")
    if config.execution.allow_live_broker:
        reasons.append("execution.allow_live_broker is true; live is never allowed")
    if not current_activation_state(conn).is_active:
        reasons.append("no current recurring-scheduler activation record (the operator activates it)")
    try:
        controls = strategy_config.research_controls_for(STRATEGY_ID)
    except Exception as exc:  # StrategyConfigError: fail closed with its reason
        reasons.append(f"{STRATEGY_ID} controls unavailable: {exc}")
    else:
        if controls.mode != "paper":
            reasons.append(f"{STRATEGY_ID} mode is {controls.mode!r}, not 'paper'")
        if ACTIVATION_STAGES.index(controls.activation_stage) < ACTIVATION_STAGES.index(MINIMUM_STAGE):
            reasons.append(f"{STRATEGY_ID} stage {controls.activation_stage} is before {MINIMUM_STAGE}")
    evidence = None
    if not attached.overnight_gtc_evidence_path:
        reasons.append("no overnight GTC evidence recorded (external_broker.attached_orders.overnight_gtc_evidence_path)")
    else:
        try:
            evidence = load_overnight_gtc_evidence(repo_root / attached.overnight_gtc_evidence_path)
        except ValueError as exc:
            reasons.append(str(exc))
    return GateResult(not reasons, tuple(reasons), evidence if not reasons else None)


def _require_gate(conn, *, config, strategy_config, book_id, repo_root) -> GateResult:
    gate = evaluate_attached_order_gate(
        conn, config=config, strategy_config=strategy_config, book_id=book_id, repo_root=repo_root,
    )
    if not gate.allowed:
        raise eb.ExternalPaperError("ATTACHED_ORDERS_GATE_CLOSED", "; ".join(gate.reasons))
    return gate


# ---------------------------------------------------------------------------
# Identity, prices, persistence helpers
# ---------------------------------------------------------------------------


def _hash(payload: object, length: int = 32) -> str:
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    return hashlib.sha256(encoded).hexdigest()[:length]


def _client_id(book_id: str, kind: str, payload: object) -> str:
    value = f"vsa-{book_id.lower()}-{kind}-{_hash(payload)}"
    if len(value) > 64 or not re.fullmatch(r"[a-z0-9-]+", value):
        raise eb.ExternalPaperError("CLIENT_ORDER_ID_INVALID", "derived client order ID is not broker safe")
    return value


def _entry_prefix(book_id: str) -> str:
    return f"vsa-{book_id.lower()}-e-"


def broker_limit_price(value: Decimal) -> Decimal:
    """BUY limit on the broker grid, never above the signal's limit."""
    return value.quantize(Decimal("0.01") if value >= 1 else Decimal("0.0001"), rounding=ROUND_DOWN)


def broker_stop_price(value: Decimal) -> Decimal:
    """SELL stop on the broker grid, never below (looser than) the signal's stop."""
    return value.quantize(Decimal("0.01") if value >= 1 else Decimal("0.0001"), rounding=ROUND_UP)


def _session_of(moment: datetime) -> date:
    return moment.astimezone(MARKET_TZ).date()


def _parse_ts(value: object) -> datetime:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise eb.ExternalPaperError("INVALID_TIMESTAMP", "timestamp must be timezone-aware")
    return parsed.astimezone(timezone.utc)


def _event_intent(base: dict, *, quantity: int, price: str, config: PaperBooksConfiguration) -> dict:
    return {
        "book_id": base["book_id"], "paper_order_intent_id": base["paper_order_intent_id"],
        "quantity": str(quantity), "limit_price": price, "_external_config_hash": config.config_hash,
    }


def _record_state(
    conn, lease: eb.OrderLeaseHandle, *, event_intent: dict, client_order_id: str, payload_hash: str,
    fingerprint: str, new_state: str, reason: str, now: datetime, operator: str,
    broker_order_id: str | None = None, error_code: str | None = None,
) -> dict | None:
    """Append one order event when the state changes (external_broker's
    append-only chain and transition table). Same-state observations are not
    re-recorded."""
    current = eb._current_event(conn, event_intent["book_id"], client_order_id)
    if current is not None and current["new_state"] == new_state:
        return None
    with lease.fenced_write():
        return eb._append_event(
            conn, intent=event_intent, client_order_id=client_order_id, payload_hash=payload_hash,
            account_fingerprint=fingerprint, new_state=new_state, operator=operator, reason=reason, now=now,
            broker_order_id=broker_order_id, error_code=error_code, commit=False,
        )


def _critical(
    conn, *, config: PaperBooksConfiguration, book_id: str, intent: dict | None, scope: str,
    fingerprint: str | None, status: str, details: dict, now: datetime,
    lease: eb.OrderLeaseHandle | None = None,
) -> dict:
    """A critical reconciliation row: blocks new entries (external_broker._safety_checks)
    until `reconcile_attached_orders` records a passing row for the scope."""
    record = {
        "reconciliation_id": eb._digest("per_", [book_id, scope, status, details, now.isoformat()], 40),
        "book_id": book_id, "paper_order_intent_id": intent["paper_order_intent_id"] if intent else None,
        "client_order_id": scope, "account_fingerprint": fingerprint, "status": status,
        "statuses": (status,), "details": details, "critical": 1, "created_at": now.isoformat(),
        "policy_version": ATTACHED_POLICY_VERSION, "config_hash": config.config_hash,
    }
    with eb._fenced_or_plain_write(conn, lease):
        repo.save_external_reconciliation(conn, record, commit=False)
    return record


def _alert(conn, *, message: str, context: dict, now: datetime) -> None:
    raise_alert(
        conn, OperationalAlert(
            severity=SEVERITY_CRITICAL, alert_type=ALERT_TYPE_RECONCILIATION_MISMATCH, message=message,
            context=context, created_at=now,
        ), (), lambda: now,
    )


def _fingerprint(runtime: AttachedOrderRuntime, conn, book_id: str, gate: GateResult) -> str:
    fingerprint = eb._account_check(cast(eb.ExternalPaperRuntime, runtime), book_id)["account_fingerprint"]
    eb._verify_fingerprint_history(conn, book_id, fingerprint)
    eb._require_reconciliation_baseline(conn, book_id, fingerprint)
    if gate.evidence is None or gate.evidence["account_fingerprint"] != fingerprint:
        raise eb.ExternalPaperError(
            "ACCOUNT_FINGERPRINT_MISMATCH", "the overnight GTC evidence was recorded on a different paper account",
        )
    return fingerprint


def _broker_position(runtime: AttachedOrderRuntime, book_id: str, symbol: str) -> int:
    snapshot = runtime.get_external_positions(book_id)
    total = 0
    for position in snapshot.get("positions", []):
        if position.get("symbol") == symbol:
            total += eb._exact_int(position.get("quantity"), "broker position quantity")
    if total < 0:
        raise eb.ExternalPaperError("POSITION_MISMATCH", "broker reports a short position; long-only book")
    return total


def _expires_at(now: datetime) -> str:
    return (now + timedelta(seconds=300)).isoformat()


# ---------------------------------------------------------------------------
# Entries
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EntryPlan:
    intent: dict
    client_order_id: str
    payload_hash: str
    quantity: int
    limit_price: Decimal
    stop_price: Decimal
    signal_session: date
    entry_session: date
    last_valid_session: date


def _entry_plan(
    conn, *, config, strategy_config, book_id: str, intent_id: str, for_submission: bool = True,
    one_share: bool | None = None,
) -> EntryPlan:
    """`one_share` overrides the configured sizing; only `_plan_for` passes it, to rebuild an entry that was
    submitted under a sizing setting since changed. A new submission always uses the current setting."""
    intent = repo.load_order_intent(conn, book_id, intent_id)
    if intent is None:
        raise eb.ExternalPaperError("INTENT_NOT_FOUND", f"paper intent {intent_id!r} was not found in book {book_id}")
    link = get_strategy_link(conn, book_id, intent_id)
    if link is None or link.strategy_id != STRATEGY_ID:
        raise eb.ExternalPaperError("NOT_A_VOLATILE_SWING_INTENT", "intent has no volatile_swing strategy link")
    if intent["side"] != "BUY" or intent["order_type"] != "LIMIT":
        raise eb.ExternalPaperError("SIDE_NOT_ALLOWED", "attached entries are LIMIT BUY intents only (long-only)")
    risk = repo.load_risk_decision(conn, intent["risk_decision_id"])
    if risk is None or risk["book_id"] != book_id or risk["decision"] not in APPROVED_RISK_DECISIONS:
        raise eb.ExternalPaperError("INTENT_NOT_APPROVED", "paper intent has no matching approved risk decision")
    try:
        quantity = Decimal(intent["quantity"])
        limit = Decimal(intent["limit_price"])
        notional = Decimal(intent["notional_usd"])
        stop_source = link.allocation_stop or link.strategy_stop
        signal_stop = Decimal(str(stop_source))
    except (InvalidOperation, TypeError) as exc:
        raise eb.ExternalPaperError("FROZEN_INTENT_MISMATCH", "intent or stop is not a valid decimal") from exc
    if quantity <= 0 or quantity != quantity.to_integral_value() or quantity * limit != notional:
        raise eb.ExternalPaperError("FROZEN_INTENT_MISMATCH", "intent quantity/notional is not a whole, consistent order")
    if risk.get("approved_notional_usd") is not None and Decimal(risk["approved_notional_usd"]) != notional:
        raise eb.ExternalPaperError("FROZEN_INTENT_MISMATCH", "intent notional does not match the approved risk decision")
    limit_price = broker_limit_price(limit)
    stop_price = broker_stop_price(signal_stop)
    if not (Decimal("0") < stop_price < limit_price):
        # No entry without a protective stop below the entry.
        raise eb.ExternalPaperError("STOP_INVALID", "the signal's stop is not a positive price below the entry limit")
    if one_share is None:
        one_share = config.external_broker.attached_orders.one_share_per_entry
    order_quantity = 1 if one_share else int(quantity)
    broker_notional = limit_price * order_quantity
    # The caps gate a new submission only; a later, lower cap must never stop
    # an existing position's stop, exit or coverage from being managed.
    if for_submission and broker_notional > min(config.risk.max_order_notional_usd, config.external_broker.maximum_order_notional_usd):
        raise eb.ExternalPaperError("EXTERNAL_NOTIONAL_LIMIT", "entry notional exceeds the strictest configured cap")
    signal_session = _session_of(_parse_ts(intent["as_of"]))
    if not is_trading_day(signal_session):
        raise eb.ExternalPaperError("SIGNAL_SESSION_INVALID", "intent as_of is not on a trading session")
    validity = strategy_config.research_controls_for(STRATEGY_ID).signal_validity_sessions
    identity = {
        "book_id": book_id, "paper_order_intent_id": intent_id, "symbol": intent["symbol"], "side": "BUY",
        "quantity": order_quantity, "limit_price": str(limit_price), "stop_price": str(stop_price),
        "order_class": "OTO", "time_in_force": "GTC", "policy": ATTACHED_POLICY_VERSION,
    }
    return EntryPlan(
        intent=intent, client_order_id=_client_id(book_id, "e", identity), payload_hash=_hash(identity, 64),
        quantity=order_quantity, limit_price=limit_price, stop_price=stop_price, signal_session=signal_session,
        entry_session=next_trading_session(signal_session),
        last_valid_session=add_trading_days(signal_session, max(1, int(validity))),
    )


def new_entry_block_reasons(
    conn, *, config: PaperBooksConfiguration, book_id: str, kill_switch_enabled: bool,
) -> tuple[str, ...]:
    """Every reason new entries are blocked. None of these touches a resting stop."""
    reasons = []
    if kill_switch_enabled:
        reasons.append("kill switch is enabled")
    if safety_pause.is_paused(conn, book_id):
        reasons.append(f"book {book_id} is paused for new entries (daily loss / drawdown breaker)")
    try:
        eb._safety_checks(conn, book_id)
    except eb.ExternalPaperError as exc:
        reasons.append(f"{exc.code}: {exc.message}")
    book = repo.load_book(conn, book_id)
    if book is None or book.status != BOOK_STATUS_ACTIVE:
        reasons.append(f"paper book {book_id} is not ACTIVE")
    return tuple(reasons)


def _check_entry_tree(order: dict, plan: EntryPlan) -> list[str]:
    problems = []
    if order["client_order_id"] != plan.client_order_id:
        problems.append("client_order_id")
    if (order["order_class"], order["order_type"], order["side"], order["time_in_force"]) != ("OTO", "LIMIT", "BUY", "GTC"):
        problems.append("order shape")
    if order["symbol"] != plan.intent["symbol"] or order["quantity"] != plan.quantity:
        problems.append("symbol/quantity")
    if order["limit_price"] is None or Decimal(order["limit_price"]) != plan.limit_price:
        problems.append("limit_price")
    legs = [leg for leg in order["legs"] if leg["broker_state"] != "replaced"]
    if len(legs) != 1 or legs[0]["stop_price"] is None or Decimal(legs[0]["stop_price"]) < plan.stop_price:
        problems.append("stop leg missing or looser than the signal stop")
    elif legs[0]["time_in_force"] != "GTC":
        problems.append("stop leg is not GTC")
    elif (legs[0]["quantity"] != order["quantity"] if order["filled_quantity"] == 0
          else legs[0]["quantity"] < order["filled_quantity"]):
        # Before a fill the leg is sized to the parent; after one it must cover every filled share.
        problems.append("stop leg does not cover the entry quantity")
    return problems


def submit_attached_entry(
    conn: sqlite3.Connection, *, book_id: str, paper_order_intent_id: str, runtime: AttachedOrderRuntime,
    config: PaperBooksConfiguration, strategy_config: StrategyConfig, repo_root: Path, operator: str,
    kill_switch_enabled: bool, clock: Callable[[], datetime] | None = None,
) -> dict:
    """Submit (or, after a crash, resolve) one OTO GTC entry. Never submits a
    second order for an intent: the client order id is deterministic, and any
    existing event means "look it up", never "submit again"."""
    now = eb._now(clock)
    operator = eb._bounded(operator, "operator", 128)
    gate = _require_gate(conn, config=config, strategy_config=strategy_config, book_id=book_id, repo_root=repo_root)
    plan = _entry_plan(conn, config=config, strategy_config=strategy_config, book_id=book_id, intent_id=paper_order_intent_id)
    event_intent = _event_intent(plan.intent, quantity=plan.quantity, price=str(plan.limit_price), config=config)
    with eb._order_lease(conn, book_id, plan.client_order_id, operation="ATTACHED_ENTRY", now=now,
                         config=config, clock=clock) as lease:
        current = eb._current_event(conn, book_id, plan.client_order_id)
        if current is not None:
            lease.heartbeat_or_raise()
            fingerprint = _fingerprint(runtime, conn, book_id, gate)
            return _resolve_entry(conn, lease, plan=plan, event_intent=event_intent, runtime=runtime,
                                  fingerprint=fingerprint, config=config, now=now, operator=operator)
        blocked = new_entry_block_reasons(conn, config=config, book_id=book_id, kill_switch_enabled=kill_switch_enabled)
        if blocked:
            raise eb.ExternalPaperError("NEW_ENTRIES_BLOCKED", "; ".join(blocked))
        if plan.intent["status"] in eb.TERMINAL_STATES:
            raise eb.ExternalPaperError("INTENT_NOT_ELIGIBLE_FOR_EXTERNAL", "paper intent is already terminal")
        claim = repo.load_execution_namespace_claim(conn, book_id, paper_order_intent_id)
        if claim is not None and claim["execution_namespace"] != repo.EXECUTION_NAMESPACE_EXTERNAL:
            raise eb.ExternalPaperError("INTENT_NOT_ELIGIBLE_FOR_EXTERNAL", "intent is claimed by local execution")
        if not (regular_session_close(plan.signal_session) <= now < regular_session_open(plan.entry_session)):
            raise eb.ExternalPaperError(
                "OUTSIDE_ENTRY_WINDOW",
                f"entries are submitted after the {plan.signal_session} close and before the "
                f"{plan.entry_session} 09:30 ET open",
            )
        fingerprint = _fingerprint(runtime, conn, book_id, gate)
        reservation = eb._reserve_daily_notional(
            conn, config, book_id=book_id, fingerprint=fingerprint, client_order_id=plan.client_order_id,
            attempt_number=0, intent=event_intent, now=now,
        )
        with lease.fenced_write():
            repo.claim_execution_namespace(
                conn, book_id, paper_order_intent_id, repo.EXECUTION_NAMESPACE_EXTERNAL, now, operator, commit=False,
            )
            for state, reason in ((eb.STATE_PREVIEWED, "attached entry validated by the order manager"),
                                  (eb.STATE_SUBMISSION_REQUESTED, "attached OTO entry submission checkpoint")):
                eb._append_event(
                    conn, intent=event_intent, client_order_id=plan.client_order_id, payload_hash=plan.payload_hash,
                    account_fingerprint=fingerprint, new_state=state, operator=operator, reason=reason, now=now,
                    commit=False,
                )
        payload = {
            "book_id": book_id, "paper_order_intent_id": paper_order_intent_id,
            "client_order_id": plan.client_order_id, "symbol": plan.intent["symbol"], "side": "BUY",
            "quantity": plan.quantity, "order_class": "OTO", "limit_price": str(plan.limit_price),
            "stop_price": str(plan.stop_price), "time_in_force": "GTC", "asset_type": "equity",
            "extended_hours": False, "payload_hash": plan.payload_hash, "account_fingerprint": fingerprint,
            "expires_at": _expires_at(now),
        }
        lease.heartbeat_or_raise()
        try:
            order = runtime.submit_oto_order(payload)
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            if code == _DEFINITIVE_REJECT:
                with lease.fenced_write():
                    eb._append_event(
                        conn, intent=event_intent, client_order_id=plan.client_order_id,
                        payload_hash=plan.payload_hash, account_fingerprint=fingerprint,
                        new_state=eb.STATE_REJECTED, operator=operator, reason="broker rejected the OTO entry",
                        now=now, error_code=code, commit=False,
                    )
                    eb._settle_daily_reservation(conn, reservation_id=reservation["reservation_id"],
                                                 status=eb.STATE_REJECTED, now=now, commit=False)
                    repo.update_order_status(conn, book_id, paper_order_intent_id, eb.STATE_REJECTED, commit=False)
                release_terminal_entry_reservation(conn, lease, plan=plan, now=now)
                _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                          fingerprint=fingerprint, status=STATUS_ENTRY_REJECTED, details={"error_code": code},
                          now=now, lease=lease)
                return {"status": eb.STATE_REJECTED, "client_order_id": plan.client_order_id, "error_code": code}
            with lease.fenced_write():
                eb._append_event(
                    conn, intent=event_intent, client_order_id=plan.client_order_id, payload_hash=plan.payload_hash,
                    account_fingerprint=fingerprint, new_state=eb.STATE_UNKNOWN, operator=operator,
                    reason="attached entry outcome is ambiguous; broker lookup required", now=now,
                    error_code=code, commit=False,
                )
                eb._settle_daily_reservation(conn, reservation_id=reservation["reservation_id"],
                                             status=eb.STATE_UNKNOWN, now=now, commit=False)
            _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                      fingerprint=fingerprint, status="AMBIGUOUS_SUBMISSION", details={"error_code": code},
                      now=now, lease=lease)
            # SUBMISSION_UNKNOWN means "look it up by client id" -- never resubmit.
            try:
                lease.heartbeat_or_raise()
                return _resolve_entry(conn, lease, plan=plan, event_intent=event_intent, runtime=runtime,
                                      fingerprint=fingerprint, config=config, now=now, operator=operator)
            except Exception as lookup_exc:
                return {"status": eb.STATE_UNKNOWN, "client_order_id": plan.client_order_id, "error_code": code,
                        "lookup_error": str(getattr(lookup_exc, "code", type(lookup_exc).__name__))}
        return _apply_entry_observation(conn, lease, plan=plan, event_intent=event_intent, order=order,
                                        runtime=runtime, fingerprint=fingerprint, config=config, now=now,
                                        operator=operator, reservation_id=reservation["reservation_id"])


def _resolve_entry(conn, lease, *, plan, event_intent, runtime, fingerprint, config, now, operator) -> dict:
    order = runtime.get_order_with_legs(plan.intent["book_id"], client_order_id=plan.client_order_id)
    if order is None:
        current = eb._current_event(conn, plan.intent["book_id"], plan.client_order_id)
        if current is not None and current["new_state"] == eb.STATE_SUBMISSION_REQUESTED:
            # A crash after the checkpoint and before any response: ambiguous.
            _record_state(conn, lease, event_intent=event_intent, client_order_id=plan.client_order_id,
                          payload_hash=plan.payload_hash, fingerprint=fingerprint, new_state=eb.STATE_UNKNOWN,
                          reason="no response recorded for the submission; broker lookup found nothing yet",
                          now=now, operator=operator, error_code="SUBMISSION_NOT_VISIBLE")
        _critical(conn, config=config, book_id=plan.intent["book_id"], intent=plan.intent,
                  scope=plan.client_order_id, fingerprint=fingerprint, status="AMBIGUOUS_SUBMISSION",
                  details={"lookup": "not_found"}, now=now, lease=lease)
        return {"status": eb.STATE_UNKNOWN, "client_order_id": plan.client_order_id, "found": False}
    return _apply_entry_observation(conn, lease, plan=plan, event_intent=event_intent, order=order, runtime=runtime,
                                    fingerprint=fingerprint, config=config, now=now, operator=operator)


def _apply_entry_observation(
    conn, lease, *, plan: EntryPlan, event_intent, order, runtime, fingerprint, config, now, operator,
    reservation_id: str | None = None,
) -> dict:
    book_id = plan.intent["book_id"]
    problems = _check_entry_tree(order, plan)
    state = _STATE_FROM_BROKER.get(order["broker_state"], eb.STATE_UNKNOWN)
    current = eb._current_event(conn, book_id, plan.client_order_id)
    previous = current["new_state"] if current else eb.STATE_NOT_SUBMITTED
    if state != previous and state not in eb._TRANSITIONS.get(previous, set()):
        problems.append(f"broker state {order['broker_state']} does not follow local state {previous}")
    else:
        _record_state(conn, lease, event_intent=event_intent, client_order_id=plan.client_order_id,
                      payload_hash=plan.payload_hash, fingerprint=fingerprint, new_state=state,
                      reason=f"broker state {order['broker_state']}", now=now, operator=operator,
                      broker_order_id=order["broker_order_id"])
        if reservation_id is None:
            row = repo.load_active_attempt_reservation(conn, plan.client_order_id, 0, fingerprint, book_id)
            reservation_id = row["reservation_id"] if row and row["state"] in ("RESERVED", "RECONCILIATION_REQUIRED") else None
        if reservation_id is not None and state != eb.STATE_UNKNOWN:
            with lease.fenced_write():
                eb._settle_daily_reservation(conn, reservation_id=reservation_id, status=state, now=now, commit=False)
        if state != eb.STATE_UNKNOWN:
            with lease.fenced_write():
                repo.update_order_status(conn, book_id, plan.intent["paper_order_intent_id"], state, commit=False)
        if state in eb.TERMINAL_STATES:
            release_terminal_entry_reservation(conn, lease, plan=plan, now=now)
    if problems:
        _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                  fingerprint=fingerprint, status="BROKER_ORDER_MISMATCH", details={"problems": problems}, now=now,
                  lease=lease)
        if order["filled_quantity"] == 0 and order["broker_state"] not in _TERMINAL:
            # No entry may stand without its stop: cancel it before it can fill.
            lease.heartbeat_or_raise()
            runtime.cancel_attached_order(book_id, order["broker_order_id"], fingerprint)
        return {"status": "MISMATCH", "client_order_id": plan.client_order_id, "problems": problems, "order": order}
    return {"status": state, "client_order_id": plan.client_order_id, "order": order}


def pending_attached_entry_intents(conn: sqlite3.Connection, book_id: str) -> list[str]:
    """Approved, non-terminal volatile_swing BUY intents with no attached order yet, oldest first."""
    rows = conn.execute(
        "SELECT o.paper_order_intent_id FROM paper_book_orders o JOIN paper_book_strategy_links l "
        "ON l.book_id = o.book_id AND l.paper_order_intent_id = o.paper_order_intent_id "
        "WHERE o.book_id = ? AND o.side = 'BUY' AND l.strategy_id = ? AND o.status = 'PENDING_SUBMISSION' "
        "AND NOT EXISTS (SELECT 1 FROM paper_external_order_events e WHERE e.book_id = o.book_id "
        "AND e.paper_order_intent_id = o.paper_order_intent_id) ORDER BY o.created_at, o.paper_order_intent_id",
        (book_id, STRATEGY_ID),
    ).fetchall()
    return [row["paper_order_intent_id"] for row in rows]


def submit_attached_entries(
    conn: sqlite3.Connection, *, book_id: str, runtime: AttachedOrderRuntime, config: PaperBooksConfiguration,
    strategy_config: StrategyConfig, repo_root: Path, operator: str, kill_switch_enabled: bool,
    clock: Callable[[], datetime] | None = None,
) -> dict:
    """Submit every pending entry; the first fault stops the batch (fail closed)."""
    results = []
    for intent_id in pending_attached_entry_intents(conn, book_id):
        try:
            result = submit_attached_entry(
                conn, book_id=book_id, paper_order_intent_id=intent_id, runtime=runtime, config=config,
                strategy_config=strategy_config, repo_root=repo_root, operator=operator,
                kill_switch_enabled=kill_switch_enabled, clock=clock,
            )
        except eb.ExternalPaperError as exc:
            results.append({"paper_order_intent_id": intent_id, "status": "REFUSED", "error_code": exc.code,
                            "message": exc.message})
            break
        results.append({"paper_order_intent_id": intent_id, **{k: v for k, v in result.items() if k != "order"}})
        if result["status"] not in (eb.STATE_SUBMITTED, eb.STATE_PARTIALLY_FILLED, eb.STATE_FILLED):
            break
    return {"book_id": book_id, "results": results}


# ---------------------------------------------------------------------------
# Tracked entries, coverage, exits
# ---------------------------------------------------------------------------


@dataclass
class EntryView:
    plan: EntryPlan
    tree: dict
    stops: list[dict] = field(default_factory=list)       # working stop SELLs (legs or re-placed)
    sells: list[dict] = field(default_factory=list)       # every SELL this entry produced (incl. stop fills)
    exit_orders: list[tuple[str, dict | None, dict]] = field(default_factory=list)

    @property
    def filled(self) -> int:
        return self.tree["filled_quantity"]

    @property
    def sold(self) -> int:
        return sum(order["filled_quantity"] for order in self.sells)

    @property
    def held(self) -> int:
        return self.filled - self.sold

    @property
    def covered(self) -> int:
        return sum(order["quantity"] - order["filled_quantity"] for order in self.stops)


def _tracked_entries(conn, book_id: str) -> list[tuple[str, str]]:
    rows = conn.execute(
        "SELECT DISTINCT client_order_id, paper_order_intent_id FROM paper_external_order_events "
        "WHERE book_id = ? AND client_order_id LIKE ? ORDER BY client_order_id",
        (book_id, _entry_prefix(book_id) + "%"),
    ).fetchall()
    return [(row["client_order_id"], row["paper_order_intent_id"]) for row in rows]


def _child_ids(conn, book_id: str, intent_id: str, kind: str) -> list[str]:
    rows = conn.execute(
        "SELECT client_order_id, MIN(rowid) AS first FROM paper_external_order_events WHERE book_id = ? "
        "AND paper_order_intent_id = ? AND client_order_id LIKE ? GROUP BY client_order_id ORDER BY first",
        (book_id, intent_id, f"vsa-{book_id.lower()}-{kind}-%"),
    ).fetchall()
    return [row["client_order_id"] for row in rows]


def _view(conn, runtime, *, book_id: str, plan: EntryPlan) -> EntryView:
    """The entry's broker tree, its stops and every SELL it produced. Grace
    read: Alpaca shows an OTO leg `held` for a moment after its parent fills
    before it activates, so a filled parent with a `held` leg is read once
    more before anyone treats the shares as uncovered."""
    view = _read_view(conn, runtime, book_id=book_id, plan=plan)
    if view.filled > 0 and any(leg["broker_state"] == "held" for leg in view.tree["legs"]):
        view = _read_view(conn, runtime, book_id=book_id, plan=plan)
    return view


def _read_view(conn, runtime, *, book_id: str, plan: EntryPlan) -> EntryView:
    tree = runtime.get_order_with_legs(book_id, client_order_id=plan.client_order_id)
    if tree is None:
        raise eb.ExternalPaperError("ORDER_MISSING_AT_BROKER", "tracked attached entry was not found at the broker")
    view = EntryView(plan=plan, tree=tree)
    seen: set[str] = set()

    def add_stop_chain(order: dict | None) -> list[dict]:
        # A GTC-age refresh (`_client_id(book, "s", ...)`) is a new broker order
        # that is never written to the local event log, and a broker need not
        # nest a leg's replacement under the parent. Every stop is therefore
        # followed through `replaced_by` (bounded); each broker order is
        # counted once whether it is reached as a leg or through the chain.
        # Returns the orders reached only through the chain.
        reached: list[dict] = []
        for _ in range(10):
            if order is None or order["broker_order_id"] in seen:
                break
            seen.add(order["broker_order_id"])
            view.sells.append(order)
            reached.append(order)
            if order["broker_state"] in _WORKING:
                view.stops.append(order)
            if order["broker_state"] != "replaced" or not order["replaced_by"]:
                break
            order = runtime.get_order_with_legs(book_id, broker_order_id=order["replaced_by"])
        return reached[1:]

    legs = [leg for leg in tree["legs"] if leg["side"] == "SELL"]
    seen.update(leg["broker_order_id"] for leg in legs)
    unnested: list[dict] = []
    for leg in legs:
        seen.discard(leg["broker_order_id"])
        unnested.extend(add_stop_chain(leg))
    if unnested:
        # Present a leg's replacement as a leg of its parent, as a nesting
        # broker does, so the tree check and orphan sweep see the live stop.
        view.tree = {**tree, "legs": [*tree["legs"], *unnested]}
    intent_id = plan.intent["paper_order_intent_id"]
    for kind in ("r", "c", "x"):
        for client_order_id in _child_ids(conn, book_id, intent_id, kind):
            order = runtime.get_order_with_legs(book_id, client_order_id=client_order_id)
            current = eb._current_event(conn, book_id, client_order_id)
            if order is not None:
                if kind == "r":
                    add_stop_chain(order)
                elif order["broker_order_id"] not in seen:
                    seen.add(order["broker_order_id"])
                    view.sells.append(order)
            if kind == "x" and current is not None:
                view.exit_orders.append((client_order_id, order, current))
    return view


def _exit_active(conn, view: EntryView) -> bool:
    """An exit attempt exists whose own order chain has not ended."""
    if not view.exit_orders:
        return False
    client_order_id = view.exit_orders[-1][0]
    current = eb._current_event(conn, view.plan.intent["book_id"], client_order_id)
    return current is not None and current["new_state"] not in eb.TERMINAL_STATES


def _plan_for(conn, *, config, strategy_config, book_id: str, entry_client_id: str, intent_id: str) -> EntryPlan:
    """Rebuild a tracked entry's plan from the identity it was submitted with. The submitted quantity is part of
    that identity and follows `one_share_per_entry` at submission time; the operator may have changed the setting
    since, so either sizing is accepted when it derives the stored client order id (which commits to the rest of
    the frozen intent too). Anything else is still a mismatch."""
    configured = config.external_broker.attached_orders.one_share_per_entry
    for one_share in (configured, not configured):
        plan = _entry_plan(conn, config=config, strategy_config=strategy_config, book_id=book_id,
                           intent_id=intent_id, for_submission=False, one_share=one_share)
        if plan.client_order_id == entry_client_id:
            return plan
    raise eb.ExternalPaperError("FROZEN_INTENT_MISMATCH", "intent no longer derives its submitted client order id")


def _child_order(
    conn, lease, runtime, *, plan: EntryPlan, kind: str, ordinal: int, quantity: int, order_type: str,
    time_in_force: str, stop_price: Decimal | None, fingerprint: str, config, now, operator, reason: str,
) -> dict:
    """Submit (or look up) one SELL tied to an entry: exit (x), corrective (c)
    or re-placed stop (r). Deterministic client id; an existing event means
    look up, never resubmit."""
    book_id = plan.intent["book_id"]
    identity = {"entry": plan.client_order_id, "kind": kind, "ordinal": ordinal}
    client_order_id = _client_id(book_id, kind, identity)
    payload_hash = _hash({**identity, "quantity": quantity, "type": order_type, "stop": str(stop_price)}, 64)
    event_intent = _event_intent(plan.intent, quantity=quantity,
                                 price=str(stop_price) if stop_price is not None else order_type, config=config)
    current = eb._current_event(conn, book_id, client_order_id)
    if current is not None and current["new_state"] not in (eb.STATE_PREVIEWED,):
        lease.heartbeat_or_raise()
        order = runtime.get_order_with_legs(book_id, client_order_id=client_order_id)
        if order is not None:
            _observe_child(conn, lease, plan=plan, client_order_id=client_order_id, order=order,
                           fingerprint=fingerprint, config=config, now=now, operator=operator)
        return {"client_order_id": client_order_id, "order": order}
    with lease.fenced_write():
        if current is None:
            eb._append_event(conn, intent=event_intent, client_order_id=client_order_id, payload_hash=payload_hash,
                             account_fingerprint=fingerprint, new_state=eb.STATE_PREVIEWED, operator=operator,
                             reason=reason, now=now, commit=False)
        eb._append_event(conn, intent=event_intent, client_order_id=client_order_id, payload_hash=payload_hash,
                         account_fingerprint=fingerprint, new_state=eb.STATE_SUBMISSION_REQUESTED,
                         operator=operator, reason=reason, now=now, commit=False)
    payload = {
        "book_id": book_id, "paper_order_intent_id": plan.intent["paper_order_intent_id"],
        "client_order_id": client_order_id, "symbol": plan.intent["symbol"], "side": "SELL", "quantity": quantity,
        "order_type": order_type, "limit_price": None,
        "stop_price": str(stop_price) if stop_price is not None else None, "time_in_force": time_in_force,
        "asset_type": "equity", "extended_hours": False, "payload_hash": payload_hash,
        "account_fingerprint": fingerprint, "expires_at": _expires_at(now),
    }
    lease.heartbeat_or_raise()
    try:
        order = runtime.submit_exit_order(payload)
    except Exception as exc:
        code = str(getattr(exc, "code", type(exc).__name__))
        state = eb.STATE_REJECTED if code == _DEFINITIVE_REJECT else eb.STATE_UNKNOWN
        _record_state(conn, lease, event_intent=event_intent, client_order_id=client_order_id,
                      payload_hash=payload_hash, fingerprint=fingerprint, new_state=state,
                      reason=f"{kind} SELL submission failed", now=now, operator=operator, error_code=code)
        order = None
        if state == eb.STATE_UNKNOWN:
            lease.heartbeat_or_raise()
            order = runtime.get_order_with_legs(book_id, client_order_id=client_order_id)
            if order is not None:
                _observe_child(conn, lease, plan=plan, client_order_id=client_order_id, order=order,
                               fingerprint=fingerprint, config=config, now=now, operator=operator)
        return {"client_order_id": client_order_id, "order": order, "error_code": code}
    _observe_child(conn, lease, plan=plan, client_order_id=client_order_id, order=order, fingerprint=fingerprint,
                   config=config, now=now, operator=operator)
    return {"client_order_id": client_order_id, "order": order}


def _observe_child(conn, lease, *, plan, client_order_id, order, fingerprint, config, now, operator) -> None:
    current = eb._current_event(conn, plan.intent["book_id"], client_order_id)
    state = _STATE_FROM_BROKER.get(order["broker_state"], eb.STATE_UNKNOWN)
    if current is None or state == current["new_state"] or state not in eb._TRANSITIONS.get(current["new_state"], set()):
        return
    event_intent = {
        "book_id": current["book_id"], "paper_order_intent_id": current["paper_order_intent_id"],
        "quantity": current["quantity"], "limit_price": current["limit_price"],
        "_external_config_hash": config.config_hash,
    }
    _record_state(conn, lease, event_intent=event_intent, client_order_id=client_order_id,
                  payload_hash=current["payload_hash"], fingerprint=fingerprint, new_state=state,
                  reason=f"broker state {order['broker_state']}", now=now, operator=operator,
                  broker_order_id=order["broker_order_id"])


def _cancel_and_confirm(conn, lease, runtime, *, book_id: str, order: dict, fingerprint: str) -> dict:
    """Cancel one order and re-read it; confirmed only when the broker shows
    it terminal (a `pending_cancel` is not a confirmation)."""
    lease.heartbeat_or_raise()
    try:
        runtime.cancel_attached_order(book_id, order["broker_order_id"], fingerprint)
    except Exception:
        pass  # the re-read below is the only truth
    lease.heartbeat_or_raise()
    observed = runtime.get_order_with_legs(book_id, broker_order_id=order["broker_order_id"])
    if observed is None:
        raise eb.ExternalPaperError("ORDER_MISSING_AT_BROKER", "cancelled order is no longer visible")
    return observed


def _in_regular_session(now: datetime) -> bool:
    return is_market_open(now)


def _previous_stop(view: EntryView) -> Decimal:
    """The level protection last rested at: the highest stop this entry ever
    had (a replacement only ever keeps or raises it)."""
    levels = [view.plan.stop_price]
    for order in view.sells:
        if order["order_type"] == "STOP" and order["stop_price"] is not None:
            levels.append(Decimal(order["stop_price"]))
    return max(levels)


def _advance_exit(conn, lease, runtime, view: EntryView, *, fingerprint, config, now, operator) -> dict:
    """A4 option 2, one step at a time and safe to resume after a crash:
    cancel the stop -> confirm -> SELL at most the held quantity -> confirm the
    fill. A rejected SELL, or one unfilled past the window during the regular
    session, re-places the stop at its previous level and raises a critical alert."""
    book_id = view.plan.intent["book_id"]
    attached = config.external_broker.attached_orders
    client_order_id, exit_order, exit_event = view.exit_orders[-1]
    ordinal = len(view.exit_orders)
    if exit_event["new_state"] == eb.STATE_PREVIEWED:
        # Exit requested, SELL not yet submitted. A partly filled entry whose BUY still works could buy more
        # shares after its stop is taken down, so the BUY is cancelled and confirmed first, while the stop still
        # rests; the exit waits until the broker confirms it. A BUY already in `pending_cancel` (from an earlier
        # pass) can still fill, so it holds the exit back too until the broker shows it terminal.
        if view.tree["broker_state"] in _LIVE:
            observed = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=view.tree,
                                           fingerprint=fingerprint)
            if observed["broker_state"] not in _TERMINAL:
                return {"exit": "WAITING_FOR_ENTRY_CANCEL", "entry_state": observed["broker_state"]}
            view = _view(conn, runtime, book_id=book_id, plan=view.plan)
        # Then take the stop down. A stop already in `pending_cancel` (from an earlier pass) is not in
        # `view.stops` but can still fill, so it must be confirmed terminal too before the SELL.
        live_stops = [order for order in view.sells
                      if order["order_type"] == "STOP" and order["broker_state"] in _LIVE]
        for stop in live_stops:
            observed = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=stop, fingerprint=fingerprint)
            if observed["broker_state"] != "canceled":
                if observed["broker_state"] == "filled":
                    view.sells.append(observed)
                    continue
                return {"exit": "WAITING_FOR_STOP_CANCEL", "stop_state": observed["broker_state"]}
        # Re-read the stops' fills: a stop that triggered before the cancel sold shares.
        view = _view(conn, runtime, book_id=book_id, plan=view.plan)
        held = min(view.held, _broker_position(runtime, book_id, view.plan.intent["symbol"]))
        if held <= 0:
            # Nothing left to sell (a stop filled first): close the attempt with no order.
            marker = {"book_id": book_id, "paper_order_intent_id": exit_event["paper_order_intent_id"],
                      "quantity": exit_event["quantity"], "limit_price": exit_event["limit_price"],
                      "_external_config_hash": config.config_hash}
            for state in (eb.STATE_SUBMISSION_REQUESTED, eb.STATE_CANCELLED):
                _record_state(conn, lease, event_intent=marker, client_order_id=client_order_id,
                              payload_hash=exit_event["payload_hash"], fingerprint=fingerprint, new_state=state,
                              reason="nothing held; exit closed with no SELL", now=now, operator=operator)
            return {"exit": "NOTHING_HELD"}
        # Never sell more than is held: min(entry's held shares, broker position).
        result = _child_order(conn, lease, runtime, plan=view.plan, kind="x", ordinal=ordinal, quantity=held,
                              order_type="MARKET", time_in_force="DAY", stop_price=None, fingerprint=fingerprint,
                              config=config, now=now, operator=operator,
                              reason=f"exit SELL ({exit_event['reason']})")
        exit_order = result["order"]
        if exit_order is None:
            if result.get("error_code") == _DEFINITIVE_REJECT:
                return _exit_failed(conn, lease, runtime, view, fingerprint=fingerprint, config=config, now=now,
                                    operator=operator, why=f"exit SELL rejected ({_DEFINITIVE_REJECT})")
            return _exit_outcome_unknown(conn, lease, view, client_order_id=client_order_id,
                                         fingerprint=fingerprint, config=config, now=now,
                                         why=f"exit SELL outcome unknown ({result.get('error_code')})")
    if exit_order is None:
        # The SELL was submitted (or its submission's outcome is unknown) but the broker does not show it. It may
        # have been accepted and not be visible yet, so a stop placed now could compete with a live SELL. Only
        # once it has stayed invisible past the exit window, measured from our own submission checkpoint, is the
        # broker's not-found taken as final and protection restored.
        submitted = _submission_requested_at(conn, book_id, client_order_id, default=now)
        window = timedelta(seconds=attached.exit_fill_timeout_seconds)
        if now - submitted <= window:
            return _exit_outcome_unknown(conn, lease, view, client_order_id=client_order_id,
                                         fingerprint=fingerprint, config=config, now=now,
                                         why="exit SELL is not visible at the broker yet")
        # `_exit_failed` re-reads the broker and closes the attempt only once that SELL is still absent (or has
        # surfaced and been confirmed terminal); a SELL that surfaces with its cancel unconfirmed keeps the
        # attempt open, so later passes keep waiting on it instead of selling beside it.
        return _exit_failed(conn, lease, runtime, view, fingerprint=fingerprint, config=config, now=now,
                            operator=operator, why="exit SELL still not visible at the broker after the exit window",
                            close_if_absent=(client_order_id, exit_event))
    _observe_child(conn, lease, plan=view.plan, client_order_id=client_order_id, order=exit_order,
                   fingerprint=fingerprint, config=config, now=now, operator=operator)
    state = exit_order["broker_state"]
    if state == "filled":
        return {"exit": "FILLED", "client_order_id": client_order_id}
    if state in ("rejected", "canceled", "expired", "done_for_day", "stopped", "suspended"):
        return _exit_failed(conn, lease, runtime, view, fingerprint=fingerprint, config=config, now=now,
                            operator=operator, why=f"exit SELL ended {state}")
    if _in_regular_session(now):
        # The window runs on this process's clock: from our own submission
        # checkpoint (or the session open, for a SELL queued before it).
        submitted = _submission_requested_at(conn, book_id, client_order_id, default=now)
        session_open = regular_session_open(_session_of(now)).astimezone(timezone.utc)
        started = max(submitted, session_open)
        if now - started > timedelta(seconds=attached.exit_fill_timeout_seconds):
            observed = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=exit_order,
                                           fingerprint=fingerprint)
            _observe_child(conn, lease, plan=view.plan, client_order_id=client_order_id, order=observed,
                           fingerprint=fingerprint, config=config, now=now, operator=operator)
            if observed["broker_state"] == "filled":
                return {"exit": "FILLED", "client_order_id": client_order_id}
            if observed["broker_state"] not in _TERMINAL:
                return {"exit": "WAITING_FOR_EXIT_CANCEL"}
            return _exit_failed(conn, lease, runtime, view, fingerprint=fingerprint, config=config, now=now,
                                operator=operator, why="exit SELL not filled within the configured window")
    return {"exit": "WORKING", "client_order_id": client_order_id}


def _submission_requested_at(conn, book_id: str, client_order_id: str, *, default: datetime) -> datetime:
    """Our own checkpoint for an order's submission (this process's clock), or `default` without one."""
    row = conn.execute(
        "SELECT created_at FROM paper_external_order_events WHERE book_id = ? AND client_order_id = ? "
        "AND new_state = ? ORDER BY rowid DESC LIMIT 1",
        (book_id, client_order_id, eb.STATE_SUBMISSION_REQUESTED),
    ).fetchone()
    return _parse_ts(row["created_at"]) if row else default


def _exit_outcome_unknown(conn, lease, view: EntryView, *, client_order_id: str, fingerprint, config, now,
                          why: str) -> dict:
    """The exit SELL may be live at the broker: re-placing the stop now could leave two competing SELLs. Halt
    new entries and leave the attempt open; the next pass looks the SELL up again (never resubmits)."""
    book_id = view.plan.intent["book_id"]
    details = {"why": why, "exit_client_order_id": client_order_id}
    _critical(conn, config=config, book_id=book_id, intent=view.plan.intent, scope=view.plan.client_order_id,
              fingerprint=fingerprint, status=STATUS_EXIT_OUTCOME_UNKNOWN, details=details, now=now, lease=lease)
    _alert(conn, message=f"volatile_swing exit outcome unknown for {view.plan.intent['symbol']}: {why}; "
                         "stop not re-placed while the SELL may be working",
           context={"book_id": book_id, "entry": view.plan.client_order_id, **details}, now=now)
    return {"exit": "EXIT_OUTCOME_UNKNOWN", **details}


def _exit_failed(conn, lease, runtime, view: EntryView, *, fingerprint, config, now, operator, why: str,
                 close_if_absent: tuple[str, dict] | None = None) -> dict:
    """Restore protection after an exit that did not complete. `close_if_absent` names an exit attempt whose
    SELL was never seen at the broker: it is closed locally only after the re-read below still does not show
    it, or shows it terminal (its own state is then recorded from the broker)."""
    book_id = view.plan.intent["book_id"]
    view = _view(conn, runtime, book_id=book_id, plan=view.plan)
    # Never restore a stop beside an exit SELL that is still working: cancel and confirm it first.
    for exit_client_id, exit_order, _event in view.exit_orders:
        if exit_order is None or exit_order["broker_state"] not in _LIVE:
            continue
        observed = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=exit_order,
                                       fingerprint=fingerprint)
        _observe_child(conn, lease, plan=view.plan, client_order_id=exit_client_id, order=observed,
                       fingerprint=fingerprint, config=config, now=now, operator=operator)
        if observed["broker_state"] not in _TERMINAL:
            return {"exit": "WAITING_FOR_EXIT_CANCEL", "exit_client_order_id": exit_client_id}
        view = _view(conn, runtime, book_id=book_id, plan=view.plan)
    if close_if_absent is not None:
        absent_id, absent_event = close_if_absent
        surfaced = next((order for cid, order, _ in view.exit_orders if cid == absent_id), None)
        if surfaced is None:
            marker = {"book_id": book_id, "paper_order_intent_id": absent_event["paper_order_intent_id"],
                      "quantity": absent_event["quantity"], "limit_price": absent_event["limit_price"],
                      "_external_config_hash": config.config_hash}
            _record_state(conn, lease, event_intent=marker, client_order_id=absent_id,
                          payload_hash=absent_event["payload_hash"], fingerprint=fingerprint,
                          new_state=eb.STATE_CANCELLED, now=now, operator=operator,
                          reason="exit SELL not found at the broker past the exit window")
        else:
            # It surfaced already terminal (the loop above only handles live ones): record what the broker shows.
            _observe_child(conn, lease, plan=view.plan, client_order_id=absent_id, order=surfaced,
                           fingerprint=fingerprint, config=config, now=now, operator=operator)
            if surfaced["broker_state"] == "filled":
                return {"exit": "FILLED", "client_order_id": absent_id}
    held = min(view.held, _broker_position(runtime, book_id, view.plan.intent["symbol"]))
    uncovered = held - view.covered
    restop = None
    if uncovered > 0:
        level = _previous_stop(view)
        ordinal = len(_child_ids(conn, book_id, view.plan.intent["paper_order_intent_id"], "r")) + 1
        restop = _child_order(conn, lease, runtime, plan=view.plan, kind="r", ordinal=ordinal, quantity=uncovered,
                              order_type="STOP", time_in_force="GTC", stop_price=level, fingerprint=fingerprint,
                              config=config, now=now, operator=operator, reason="re-place stop after a failed exit")
    protected = restop is None or (restop["order"] is not None and restop["order"]["broker_state"] in _WORKING)
    status = STATUS_EXIT_FAILED if protected else STATUS_STOP_UNPROTECTED
    details = {"why": why, "held": held, "re_placed_stop": None if restop is None else restop["client_order_id"]}
    _critical(conn, config=config, book_id=book_id, intent=view.plan.intent, scope=view.plan.client_order_id,
              fingerprint=fingerprint, status=status, details=details, now=now, lease=lease)
    _alert(conn, message=f"volatile_swing exit failed for {view.plan.intent['symbol']}: {why}; "
                         + ("stop re-placed" if protected else "STOP NOT RE-PLACED, position unprotected"),
           context={"book_id": book_id, "entry": view.plan.client_order_id, **details}, now=now)
    return {"exit": "FAILED_STOP_REPLACED" if protected else "FAILED_UNPROTECTED", **details}


def request_attached_exit(
    conn: sqlite3.Connection, *, book_id: str, paper_order_intent_id: str, exit_reason: str,
    runtime: AttachedOrderRuntime, config: PaperBooksConfiguration, strategy_config: StrategyConfig,
    repo_root: Path, operator: str, clock: Callable[[], datetime] | None = None,
    exit_decision_id: str | None = None,
) -> dict:
    """Start (or continue) the exit of one entry's position. Allowed under
    the kill switch and the loss/drawdown pauses: exits reduce risk.

    `exit_decision_id` (from `run_attached_exits`) is recorded in the new
    attempt's event reason, so each lifecycle exit decision starts at most
    one attempt."""
    if exit_reason not in EXIT_REASONS:
        raise eb.ExternalPaperError("EXIT_REASON_INVALID", f"exit_reason must be one of {EXIT_REASONS}")
    now = eb._now(clock)
    operator = eb._bounded(operator, "operator", 128)
    gate = _require_gate(conn, config=config, strategy_config=strategy_config, book_id=book_id, repo_root=repo_root)
    tracked = dict((intent, cid) for cid, intent in _tracked_entries(conn, book_id))
    if paper_order_intent_id not in tracked:
        raise eb.ExternalPaperError("ENTRY_NOT_TRACKED", "no attached entry exists for this intent")
    plan = _plan_for(conn, config=config, strategy_config=strategy_config, book_id=book_id,
                     entry_client_id=tracked[paper_order_intent_id], intent_id=paper_order_intent_id)
    with eb._order_lease(conn, book_id, plan.client_order_id, operation="ATTACHED_EXIT", now=now,
                         config=config, clock=clock) as lease:
        fingerprint = _fingerprint(runtime, conn, book_id, gate)
        view = _view(conn, runtime, book_id=book_id, plan=plan)
        if view.exit_orders and not _exit_active(conn, view):
            last = eb._current_event(conn, book_id, view.exit_orders[-1][0])
            if last is not None and last["new_state"] == eb.STATE_FILLED:
                return {"exit": "FILLED", "client_order_id": view.exit_orders[-1][0]}
        if not _exit_active(conn, view):
            if view.held <= 0:
                return {"exit": "NOTHING_HELD"}
            # Rechecked under the lease: an overlapping exit pass may have passed `run_attached_exits`'s early check
            # and finished (or failed) its attempt for this decision before this call took the lease.
            if exit_decision_id is not None and _decision_attempted(
                conn, book_id=book_id, intent_id=paper_order_intent_id,
                reason=_decision_reason(exit_reason, exit_decision_id),
            ):
                return {"exit": "ALREADY_ATTEMPTED"}
            ordinal = len(view.exit_orders) + 1
            identity = {"entry": plan.client_order_id, "kind": "x", "ordinal": ordinal}
            client_order_id = _client_id(book_id, "x", identity)
            payload_hash = _hash({**identity, "reason": exit_reason}, 64)
            with lease.fenced_write():
                event = eb._append_event(
                    conn, intent=_event_intent(plan.intent, quantity=view.held, price="MARKET", config=config),
                    client_order_id=client_order_id, payload_hash=payload_hash, account_fingerprint=fingerprint,
                    new_state=eb.STATE_PREVIEWED, operator=operator, now=now, commit=False,
                    reason=exit_reason if exit_decision_id is None else _decision_reason(exit_reason, exit_decision_id),
                )
            view.exit_orders.append((client_order_id, None, event))
        return _advance_exit(conn, lease, runtime, view, fingerprint=fingerprint, config=config, now=now,
                             operator=operator)


# Lifecycle exit decisions the exit pass acts on, and the A4 exit reason each becomes. The backtest sells a signal
# exit or a time stop at the open after the close that decided it, so the pass acts on the *pending* decision that
# close records; the after-the-fact EXIT_SIGNAL / EXIT_MAX_HOLDING_PERIOD (recorded a session later) still count, in
# case a pass was missed. A stop decision is not here: the broker-held GTC stop owns that exit.
_EXIT_REASON_FOR_DECISION = {
    "SIGNAL_EXIT_PENDING": "SIGNAL_EXIT", "EXIT_SIGNAL": "SIGNAL_EXIT",
    "TIME_STOP_PENDING": "TIME_STOP", "EXIT_MAX_HOLDING_PERIOD": "TIME_STOP",
    "EXIT_MANUAL_REQUEST": "OPERATOR_EXIT",
}


def _decision_reason(exit_reason: str, exit_decision_id: str) -> str:
    return f"{exit_reason}; exit_decision={exit_decision_id}"


def _ledger_held(conn, book_id: str, intent_id: str) -> tuple[Decimal, str | None]:
    """Shares the local ledger holds for one entry (its BUY fills less every SELL keyed to it), and when its
    first BUY filled."""
    row = conn.execute(
        "SELECT side, fill_quantity, fill_timestamp FROM paper_book_fills WHERE book_id = ? AND "
        "paper_order_intent_id = ?", (book_id, intent_id),
    ).fetchall()
    held = sum((Decimal(r["fill_quantity"]) * (1 if r["side"] == "BUY" else -1) for r in row), Decimal("0"))
    buys = [r["fill_timestamp"] for r in row if r["side"] == "BUY"]
    return held, (min(buys, key=_parse_ts) if buys else None)


def _latest_exit_decision(conn, *, book_id: str, symbol: str, since: str) -> dict | None:
    """The newest lifecycle exit decision for `symbol` made at or after the entry's first fill."""
    rows = conn.execute(
        "SELECT exit_decision_id, decision, as_of FROM paper_book_exit_decisions WHERE book_id = ? AND symbol = ?"
        f" AND decision IN ({', '.join('?' for _ in _EXIT_REASON_FOR_DECISION)})",
        (book_id, symbol, *_EXIT_REASON_FOR_DECISION),
    ).fetchall()
    eligible = [dict(r) for r in rows if _parse_ts(r["as_of"]) >= _parse_ts(since)]
    if not eligible:
        return None
    return max(eligible, key=lambda r: (_parse_ts(r["as_of"]), r["exit_decision_id"]))


def _decision_attempted(conn, *, book_id: str, intent_id: str, reason: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM paper_external_order_events WHERE book_id = ? AND paper_order_intent_id = ? "
        "AND client_order_id LIKE ? AND reason = ? LIMIT 1",
        (book_id, intent_id, f"vsa-{book_id.lower()}-x-%", reason),
    ).fetchone() is not None


def run_attached_exits(
    conn: sqlite3.Connection, *, book_id: str, runtime: AttachedOrderRuntime, config: PaperBooksConfiguration,
    strategy_config: StrategyConfig, repo_root: Path, operator: str, clock: Callable[[], datetime] | None = None,
) -> dict:
    """The exit pass (D17: during the session after the lifecycle's close run). For every tracked entry the
    local ledger still holds, the newest lifecycle exit decision since its fill (signal exit, time stop or a
    manual request; never a stop, which the broker's stop owns) starts one A4 option 2 exit through
    `request_attached_exit`. Each decision starts at most one attempt: a failed exit (stop re-placed, critical
    alert) is retried only by a later decision. An exit already in progress is left to the management pass.
    Regular session only, so a stop is never taken down while no SELL can fill. Runs under the kill switch and
    the loss/drawdown pauses (exits reduce risk). A fault on one entry is reported and the pass goes on."""
    now = eb._now(clock)
    operator = eb._bounded(operator, "operator", 128)
    gate = _require_gate(conn, config=config, strategy_config=strategy_config, book_id=book_id, repo_root=repo_root)
    if not _in_regular_session(now):
        raise eb.ExternalPaperError("OUTSIDE_REGULAR_SESSION", "the exit pass runs during the regular session only")
    fingerprint = _fingerprint(runtime, conn, book_id, gate)
    results = []
    for entry_client_id, intent_id in _tracked_entries(conn, book_id):
        intent = repo.load_order_intent(conn, book_id, intent_id)
        if intent is None:
            continue
        held, first_fill = _ledger_held(conn, book_id, intent_id)
        if held <= 0 or first_fill is None:
            continue
        decision = _latest_exit_decision(conn, book_id=book_id, symbol=intent["symbol"], since=first_fill)
        if decision is None:
            continue
        exit_reason = _EXIT_REASON_FOR_DECISION[decision["decision"]]
        item = {"paper_order_intent_id": intent_id, "symbol": intent["symbol"],
                "exit_decision_id": decision["exit_decision_id"], "exit_reason": exit_reason}
        if _decision_attempted(conn, book_id=book_id, intent_id=intent_id,
                               reason=_decision_reason(exit_reason, decision["exit_decision_id"])):
            results.append({**item, "exit": "ALREADY_ATTEMPTED"})
            continue
        try:
            outcome = request_attached_exit(
                conn, book_id=book_id, paper_order_intent_id=intent_id, exit_reason=exit_reason, runtime=runtime,
                config=config, strategy_config=strategy_config, repo_root=repo_root, operator=operator, clock=clock,
                exit_decision_id=decision["exit_decision_id"],
            )
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            if code == "ORDER_LEASE_HELD":
                results.append({**item, "exit": "SKIPPED_LEASE_HELD"})
                continue
            # The exit may have stopped part way (the stop taken down, no SELL yet): the management pass resumes an
            # exit in progress, and new entries halt until reconciliation passes.
            _critical(conn, config=config, book_id=book_id, intent=intent, scope=entry_client_id,
                      fingerprint=fingerprint, status=STATUS_MANAGER_FAULT,
                      details={"error_code": code, "message": str(exc)[:300], "pass": "exit"}, now=now)
            results.append({**item, "exit": STATUS_MANAGER_FAULT, "error_code": code})
            continue
        results.append({**item, **outcome})
    return {"book_id": book_id, "results": results}


def _manage_one(conn, lease, runtime, *, plan: EntryPlan, fingerprint, config, now, operator) -> dict:
    book_id = plan.intent["book_id"]
    attached = config.external_broker.attached_orders
    event_intent = _event_intent(plan.intent, quantity=plan.quantity, price=str(plan.limit_price), config=config)
    view = _view(conn, runtime, book_id=book_id, plan=plan)
    untimed: list[dict] = []
    unapplied: list[dict] = []
    record_broker_fills(conn, lease, view=view, fingerprint=fingerprint, now=now, unrecoverable=untimed,
                        ledger_mismatches=unapplied)
    if untimed:
        # Entries halt until reconciliation passes; this entry's stop, coverage and exit are still managed below.
        _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                  fingerprint=fingerprint, status=STATUS_FILL_TIME_UNRECOVERABLE,
                  details={"orders": untimed[:5]}, now=now, lease=lease)
    if unapplied:
        _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                  fingerprint=fingerprint, status=STATUS_LEDGER_MISMATCH,
                  details={"orders": unapplied[:5]}, now=now, lease=lease)
    observed = _apply_entry_observation(conn, lease, plan=plan, event_intent=event_intent, order=view.tree,
                                        runtime=runtime, fingerprint=fingerprint, config=config, now=now,
                                        operator=operator)
    actions: list[str] = []
    if observed["status"] == "MISMATCH":
        return {"client_order_id": plan.client_order_id, "status": "MISMATCH", "problems": observed["problems"]}
    # 1. Validity window: an entry not filled by its last valid session's close is cancelled (legs with it).
    tree = view.tree
    if tree["broker_state"] not in _TERMINAL and tree["filled_quantity"] < tree["quantity"] \
            and now >= regular_session_close(plan.last_valid_session):
        _record_state(conn, lease, event_intent=event_intent, client_order_id=plan.client_order_id,
                      payload_hash=plan.payload_hash, fingerprint=fingerprint, new_state=eb.STATE_CANCEL_REQUESTED,
                      reason="signal validity window ended", now=now, operator=operator,
                      broker_order_id=tree["broker_order_id"])
        cancelled = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=tree, fingerprint=fingerprint)
        actions.append(f"entry cancel: {cancelled['broker_state']}")
        view = _view(conn, runtime, book_id=book_id, plan=plan)
        _apply_entry_observation(conn, lease, plan=plan, event_intent=event_intent, order=view.tree, runtime=runtime,
                                 fingerprint=fingerprint, config=config, now=now, operator=operator)
    # 2. An exit in progress owns the stop; keep it moving.
    if _exit_active(conn, view):
        return {"client_order_id": plan.client_order_id, "actions": actions,
                **_advance_exit(conn, lease, runtime, view, fingerprint=fingerprint, config=config, now=now,
                                operator=operator)}
    # 3. Coverage after every fill: filled minus sold must be covered by working stops.
    broker_held = _broker_position(runtime, book_id, plan.intent["symbol"])
    held = view.held
    if broker_held < held:
        _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                  fingerprint=fingerprint, status="POSITION_MISMATCH",
                  details={"entry_held": held, "broker_position": broker_held}, now=now, lease=lease)
        held = broker_held
    uncovered = held - view.covered
    if uncovered > 0:
        details = {"filled": view.filled, "held": held, "covered": view.covered, "uncovered": uncovered}
        if view.tree["broker_state"] not in _TERMINAL:
            # Stop the parent first so a held leg cannot later activate against sold shares.
            cancelled = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=view.tree,
                                            fingerprint=fingerprint)
            details["parent_after_cancel"] = cancelled["broker_state"]
            if cancelled["broker_state"] in _TERMINAL:
                # The BUY can no longer fill; re-read so the SELL is sized to what the parent bought before it ended.
                view = _view(conn, runtime, book_id=book_id, plan=plan)
                held = min(view.held, _broker_position(runtime, book_id, plan.intent["symbol"]))
                uncovered = held - view.covered
                details.update(filled=view.filled, held=held, covered=view.covered, uncovered=uncovered)
        _critical(conn, config=config, book_id=book_id, intent=plan.intent, scope=plan.client_order_id,
                  fingerprint=fingerprint, status=STATUS_COVERAGE_GAP, details=details, now=now, lease=lease)
        if view.tree["broker_state"] not in _TERMINAL:
            # A parent BUY still `pending_cancel` (or whose cancel was refused) may yet buy more shares; a
            # corrective SELL now would leave those unprotected, so the pass waits for the broker to end it.
            details["waiting_for_entry_cancel"] = view.tree["broker_order_id"]
            actions.append(f"corrective SELL deferred: entry {view.tree['broker_order_id']} is not yet cancelled")
        elif uncovered <= 0:
            actions.append("entry cancel ended; no shares left uncovered")
        elif _in_regular_session(now):
            actions.extend(_corrective_sell(conn, lease, runtime, plan=plan, uncovered=uncovered, details=details,
                                            fingerprint=fingerprint, config=config, now=now, operator=operator))
        else:
            actions.append("coverage gap outside the regular session: corrective SELL deferred")
        return {"client_order_id": plan.client_order_id, "status": STATUS_COVERAGE_GAP, "actions": actions, **details}
    # 4. GTC age: re-place a resting stop at the same level before the broker's age limit.
    for stop in view.stops:
        if now - _parse_ts(stop["submitted_at"]) >= timedelta(days=attached.gtc_stop_max_age_days):
            lease.heartbeat_or_raise()
            runtime.replace_stop_order({
                "book_id": book_id, "account_fingerprint": fingerprint, "broker_order_id": stop["broker_order_id"],
                "stop_price": stop["stop_price"],
                "replacement_client_order_id": _client_id(book_id, "s", {"replaces": stop["broker_order_id"]}),
            })
            actions.append(f"stop {stop['broker_order_id']} refreshed before the GTC age limit")
    return {"client_order_id": plan.client_order_id, "status": "OK", "held": held, "covered": view.covered,
            "actions": actions}


def _corrective_sell(conn, lease, runtime, *, plan: EntryPlan, uncovered: int, details: dict, fingerprint, config,
                     now, operator) -> list[str]:
    """At most `_MAX_CORRECTIVE_ATTEMPTS` corrective SELLs per entry (one: ADR 0010 A5 "once per
    incident"), never more than the uncovered quantity.

    An existing attempt is only looked up, never resubmitted. An attempt whose outcome is unknown is not
    terminal and stays the working one. Once the broker shows the last allowed attempt ended (rejected, or
    expired/cancelled after a partial fill) with shares still uncovered, no further SELL is submitted: the
    coverage-gap incident stays open with `corrective_attempts_exhausted` and new entries stay halted
    until the operator acts. The ordinal path below is kept so a later ADR amendment that authorizes
    bounded retries only has to raise the bound."""
    book_id = plan.intent["book_id"]
    intent_id = plan.intent["paper_order_intent_id"]

    def attempt(ordinal: int, quantity: int) -> dict:
        return _child_order(conn, lease, runtime, plan=plan, kind="c", ordinal=ordinal, quantity=quantity,
                            order_type="MARKET", time_in_force="DAY", stop_price=None, fingerprint=fingerprint,
                            config=config, now=now, operator=operator,
                            reason="corrective SELL of uncovered shares (ADR 0010 A5)")

    attempts = len(_child_ids(conn, book_id, intent_id, "c"))
    if attempts:
        latest = attempt(attempts, uncovered)  # an existing attempt is only looked up, never resubmitted
        current = eb._current_event(conn, book_id, latest["client_order_id"])
        if current is None or current["new_state"] not in eb.TERMINAL_STATES:
            return [f"corrective SELL {latest['client_order_id']}"]
        if attempts >= _MAX_CORRECTIVE_ATTEMPTS:
            details["corrective_attempts_exhausted"] = attempts
            return [f"corrective SELL attempts exhausted ({attempts}); operator action required"]
        view = _view(conn, runtime, book_id=book_id, plan=plan)
        held = min(view.held, _broker_position(runtime, book_id, plan.intent["symbol"]))
        uncovered = held - view.covered
        if uncovered <= 0:
            return [f"corrective SELL {latest['client_order_id']} ended; no shares left uncovered"]
    # A SELL still in `pending_cancel` (typically a stop) does not cover but may yet fill, so no corrective SELL
    # is placed beside it: the pass waits, as the exit path does, until the broker confirms it terminal.
    view = _view(conn, runtime, book_id=book_id, plan=plan)
    pending = [order for order in view.sells if order["broker_state"] in _LIVE - _WORKING]
    if pending:
        for order in pending:
            lease.heartbeat_or_raise()
            observed = runtime.get_order_with_legs(book_id, broker_order_id=order["broker_order_id"])
            if observed is None or observed["broker_state"] not in _TERMINAL:
                details["waiting_for_cancel"] = order["broker_order_id"]
                return [f"corrective SELL deferred: {order['broker_order_id']} is still pending cancel"]
        # Every pending cancel ended; re-read so shares a stop sold before its cancel are not sold again.
        view = _view(conn, runtime, book_id=book_id, plan=plan)
        held = min(view.held, _broker_position(runtime, book_id, plan.intent["symbol"]))
        uncovered = min(uncovered, held - view.covered)
        if uncovered <= 0:
            return ["pending stop cancel ended; no shares left uncovered"]
    corrective = attempt(attempts + 1, uncovered)
    return [f"corrective SELL {corrective['client_order_id']}"]


def manage_attached_orders(
    conn: sqlite3.Connection, *, book_id: str, runtime: AttachedOrderRuntime, config: PaperBooksConfiguration,
    strategy_config: StrategyConfig, repo_root: Path, operator: str, clock: Callable[[], datetime] | None = None,
) -> dict:
    """One management pass over every tracked entry. Runs under the kill
    switch and the loss/drawdown pauses (it never opens a position). Any
    fault is recorded as a critical reconciliation for the entry, which halts
    new entries, and the pass continues with the next entry."""
    now = eb._now(clock)
    operator = eb._bounded(operator, "operator", 128)
    gate = _require_gate(conn, config=config, strategy_config=strategy_config, book_id=book_id, repo_root=repo_root)
    fingerprint = _fingerprint(runtime, conn, book_id, gate)
    results = []
    for entry_client_id, intent_id in _tracked_entries(conn, book_id):
        try:
            plan = _plan_for(conn, config=config, strategy_config=strategy_config, book_id=book_id,
                             entry_client_id=entry_client_id, intent_id=intent_id)
            with eb._order_lease(conn, book_id, entry_client_id, operation="ATTACHED_MANAGE", now=now,
                                 config=config, clock=clock) as lease:
                results.append(_manage_one(conn, lease, runtime, plan=plan, fingerprint=fingerprint, config=config,
                                           now=now, operator=operator))
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            if code == "ORDER_LEASE_HELD":
                results.append({"client_order_id": entry_client_id, "status": "SKIPPED_LEASE_HELD"})
                continue
            intent = repo.load_order_intent(conn, book_id, intent_id)
            _critical(conn, config=config, book_id=book_id, intent=intent, scope=entry_client_id,
                      fingerprint=fingerprint,
                      status="ORDER_MISSING_AT_BROKER" if code == "ORDER_MISSING_AT_BROKER" else STATUS_MANAGER_FAULT,
                      details={"error_code": code, "message": str(exc)[:300]}, now=now)
            results.append({"client_order_id": entry_client_id, "status": STATUS_MANAGER_FAULT, "error_code": code})
    return {"book_id": book_id, "results": results}


def reconcile_attached_orders(
    conn: sqlite3.Connection, *, book_id: str, runtime: AttachedOrderRuntime, config: PaperBooksConfiguration,
    strategy_config: StrategyConfig, repo_root: Path, operator: str, clock: Callable[[], datetime] | None = None,
) -> dict:
    """Leg-aware reconciliation of the whole attached book (Step 6B.3).

    Every tracked entry is read as a tree: its stop legs through their
    parent, plus every re-placed stop, exit and corrective SELL it produced.
    Checks, against one read of the broker's positions:

    * every share an entry holds is covered by a working stop (a filled
      parent whose leg still reads `held` gets one grace re-read);
    * each symbol's broker position equals the shares the tracked entries
      hold (an untracked or missing position is a mismatch);
    * no working order (stop leg, re-placed stop, `held` leg of a dead
      parent) remains for an entry that holds nothing. Such an orphan is
      cancelled and confirmed, but only once that symbol's position is
      consistent and the entry has no other open problem; otherwise it is a
      critical `ORPHAN_ORDER_OPEN`.

    A mismatch becomes a critical reconciliation for its scope (the entry, or
    `vsa-<book>-reconcile` for book-level position mismatches), which halts
    new entries through `external_broker._safety_checks`. A scope whose
    latest row is critical is cleared (`ATTACHED_ORDERS_RECONCILED`) only
    when this pass finds it fully consistent. Never cancels a stop that
    covers held shares; critical alerts still need the operator."""
    now = eb._now(clock)
    operator = eb._bounded(operator, "operator", 128)
    gate = _require_gate(conn, config=config, strategy_config=strategy_config, book_id=book_id, repo_root=repo_root)
    fingerprint = _fingerprint(runtime, conn, book_id, gate)
    latest: dict[str, dict] = {}
    for row in repo.list_external_reconciliations(conn, book_id):
        latest[row["client_order_id"] or "__book__"] = row
    positions = _broker_positions(runtime, book_id)
    checks: list[_EntryCheck] = []
    for entry_client_id, intent_id in _tracked_entries(conn, book_id):
        check = _EntryCheck(entry_client_id, intent_id)
        checks.append(check)
        try:
            with eb._order_lease(conn, book_id, entry_client_id, operation="ATTACHED_RECONCILE", now=now,
                                 config=config, clock=clock) as lease:
                _check_entry(conn, lease, runtime, check, config=config, strategy_config=strategy_config,
                             book_id=book_id, fingerprint=fingerprint, now=now)
        except Exception as exc:
            code = str(getattr(exc, "code", type(exc).__name__))
            if code == "ORDER_LEASE_HELD":
                check.problems.append("another process holds this entry's order lease; not reconciled")
            else:
                check.problems.append(code)
                check.status = "ORDER_MISSING_AT_BROKER" if code == "ORDER_MISSING_AT_BROKER" else STATUS_MANAGER_FAULT
    # Symbol level: the broker position must equal what the tracked entries hold, and what the local book
    # ledger holds (the fill bridge keeps it in step; a gap means a fill was not applied).
    held_by_symbol: dict[str, int] = {}
    for check in checks:
        if check.symbol is not None:
            held_by_symbol[check.symbol] = held_by_symbol.get(check.symbol, 0) + check.held
    ledger_by_symbol = {
        row["symbol"]: Decimal(row["quantity"]) for row in repo.list_positions(conn, book_id, open_only=True)
    }
    mismatched = {
        symbol: {"broker_position": positions.get(symbol, 0), "tracked_held": held_by_symbol.get(symbol, 0),
                 "ledger_position": str(ledger_by_symbol.get(symbol, Decimal("0")))}
        for symbol in sorted(set(positions) | set(held_by_symbol) | set(ledger_by_symbol))
        if not (positions.get(symbol, 0) == held_by_symbol.get(symbol, 0)
                == ledger_by_symbol.get(symbol, Decimal("0")))
    }
    for check in checks:
        if check.symbol in mismatched:
            check.problems.append(
                f"broker position of {check.symbol} does not match the tracked entries and the local ledger"
            )
    # Orphans: cancelled only after the position is closed and reconciled.
    for check in checks:
        if not check.orphans:
            continue
        if check.problems or check.symbol in mismatched or check.plan is None:
            check.problems.append(f"{len(check.orphans)} orphan order(s) left working (position not reconciled)")
            check.status = check.status or STATUS_ORPHAN_ORDER
            continue
        try:
            with eb._order_lease(conn, book_id, check.client_order_id, operation="ATTACHED_ORPHAN_CLEANUP",
                                 now=now, config=config, clock=clock) as lease:
                for orphan in check.orphans:
                    observed = _cancel_and_confirm(conn, lease, runtime, book_id=book_id, order=orphan,
                                                   fingerprint=fingerprint)
                    if eb._current_event(conn, book_id, observed["client_order_id"]) is not None:
                        _observe_child(conn, lease, plan=check.plan, client_order_id=observed["client_order_id"],
                                       order=observed, fingerprint=fingerprint, config=config, now=now,
                                       operator=operator)
                    if observed["broker_state"] in _TERMINAL:
                        check.orphans_cancelled.append(observed["broker_order_id"])
                    else:
                        check.problems.append(f"orphan order {observed['broker_order_id']} is still "
                                              f"{observed['broker_state']} after cancel")
                        check.status = STATUS_ORPHAN_ORDER
        except Exception as exc:
            check.problems.append(f"orphan cleanup failed: {getattr(exc, 'code', type(exc).__name__)}")
            check.status = STATUS_ORPHAN_ORDER
    report = []
    for check in checks:
        row = latest.get(check.client_order_id)
        intent = {"paper_order_intent_id": check.intent_id}
        if check.problems and check.status is not None:
            if row is None or not row["critical"] or row["status"] != check.status:
                _critical(conn, config=config, book_id=book_id, intent=intent, scope=check.client_order_id,
                          fingerprint=fingerprint, status=check.status,
                          details={"problems": check.problems[:10], "held": check.held, "covered": check.covered},
                          now=now)
        elif not check.problems and ((row is not None and row["critical"]) or check.orphans_cancelled):
            _passing(conn, config=config, book_id=book_id, scope=check.client_order_id, intent_id=check.intent_id,
                     fingerprint=fingerprint, now=now,
                     status=STATUS_RECONCILED if row is not None and row["critical"] else STATUS_ORPHANS_CANCELLED,
                     details={"cleared": row["status"] if row is not None and row["critical"] else None,
                              "orphans_cancelled": check.orphans_cancelled, "operator": operator})
        currently_critical = bool(check.problems and check.status) or (
            row is not None and bool(row["critical"]) and bool(check.problems))
        report.append({
            "client_order_id": check.client_order_id, "symbol": check.symbol, "held": check.held,
            "covered": check.covered, "cleared": not check.problems, "critical": currently_critical,
            "status": check.status, "problems": check.problems, "orphans_cancelled": check.orphans_cancelled,
        })
    book_scope = book_reconcile_scope(book_id)
    book_row = latest.get(book_scope)
    if mismatched:
        if book_row is None or not book_row["critical"] or book_row["details"] != {"mismatched": mismatched}:
            _critical(conn, config=config, book_id=book_id, intent=None, scope=book_scope, fingerprint=fingerprint,
                      status="POSITION_MISMATCH", details={"mismatched": mismatched}, now=now)
    elif book_row is not None and book_row["critical"]:
        _passing(conn, config=config, book_id=book_id, scope=book_scope, intent_id=None, fingerprint=fingerprint,
                 now=now, status=STATUS_RECONCILED, details={"cleared": book_row["status"], "operator": operator})
    report.append({"client_order_id": book_scope, "cleared": not mismatched, "critical": bool(mismatched),
                   "status": "POSITION_MISMATCH" if mismatched else None,
                   "problems": [f"{symbol}: broker {values['broker_position']} vs tracked {values['tracked_held']}"
                                f" vs ledger {values['ledger_position']}"
                                for symbol, values in mismatched.items()]})
    return {"book_id": book_id, "scopes": report, "positions": positions,
            "consistent": all(item["cleared"] for item in report)}


# The operator's passes (`volatile-swing-attached`), in the D17 day's order: submit before 09:30 ET; during the
# session exits, then manage and reconcile.
ATTACHED_PASSES = ("submit", "exits", "manage", "reconcile")


def run_attached_pass(
    conn: sqlite3.Connection, *, pass_name: str, runtime: AttachedOrderRuntime, config: PaperBooksConfiguration,
    strategy_config: StrategyConfig, repo_root: Path, operator: str, clock: Callable[[], datetime] | None = None,
) -> dict:
    """Run one pass on the book's attached orders. Every pass is behind the gate. The kill switch is the
    book database's shadow pause (`shadow-kill`), which `new_entry_block_reasons` reads: it blocks the submit
    pass only, never a stop, exit or reconciliation."""
    if pass_name not in ATTACHED_PASSES:
        raise eb.ExternalPaperError("PASS_INVALID", f"pass must be one of {ATTACHED_PASSES}")
    book_id = config.baseline.book_id
    if pass_name == "submit":
        return submit_attached_entries(
            conn, book_id=book_id, runtime=runtime, config=config, strategy_config=strategy_config,
            repo_root=repo_root, operator=operator, kill_switch_enabled=False, clock=clock,
        )
    passes = {"exits": run_attached_exits, "manage": manage_attached_orders, "reconcile": reconcile_attached_orders}
    return passes[pass_name](
        conn, book_id=book_id, runtime=runtime, config=config, strategy_config=strategy_config, repo_root=repo_root,
        operator=operator, clock=clock,
    )


def book_reconcile_scope(book_id: str) -> str:
    """The reconciliation scope for book-level (symbol position) mismatches.
    Not an entry prefix, so it never collides with an order's own scope or
    external_broker's `__book__` scope."""
    return f"vsa-{book_id.lower()}-reconcile"


@dataclass
class _EntryCheck:
    client_order_id: str
    intent_id: str
    plan: EntryPlan | None = None
    symbol: str | None = None
    held: int = 0
    covered: int = 0
    status: str | None = None
    problems: list[str] = field(default_factory=list)
    orphans: list[dict] = field(default_factory=list)
    orphans_cancelled: list[str] = field(default_factory=list)


def _broker_positions(runtime: AttachedOrderRuntime, book_id: str) -> dict[str, int]:
    snapshot = runtime.get_external_positions(book_id)
    totals: dict[str, int] = {}
    for position in snapshot.get("positions", []):
        symbol = str(position.get("symbol"))
        totals[symbol] = totals.get(symbol, 0) + eb._exact_int(position.get("quantity"), "broker position quantity")
    if any(quantity < 0 for quantity in totals.values()):
        raise eb.ExternalPaperError("POSITION_MISMATCH", "broker reports a short position; long-only book")
    return {symbol: quantity for symbol, quantity in totals.items() if quantity != 0}


def _check_entry(conn, lease, runtime, check: _EntryCheck, *, config, strategy_config, book_id: str,
                 fingerprint: str, now: datetime) -> None:
    plan = _plan_for(conn, config=config, strategy_config=strategy_config, book_id=book_id,
                     entry_client_id=check.client_order_id, intent_id=check.intent_id)
    check.plan, check.symbol = plan, plan.intent["symbol"]
    entry_event = eb._current_event(conn, book_id, check.client_order_id)
    if entry_event is None or entry_event["new_state"] in (eb.STATE_UNKNOWN, eb.STATE_SUBMISSION_REQUESTED):
        check.problems.append("entry outcome still unknown")
        check.status = "AMBIGUOUS_SUBMISSION"
    view = _view(conn, runtime, book_id=book_id, plan=plan)
    untimed: list[dict] = []
    unapplied: list[dict] = []
    record_broker_fills(conn, lease, view=view, fingerprint=fingerprint, now=now, unrecoverable=untimed,
                        ledger_mismatches=unapplied)
    if untimed:
        check.problems.append(
            f"{len(untimed)} broker fill increment(s) no longer show their execution time; not recorded"
        )
        check.status = STATUS_FILL_TIME_UNRECOVERABLE
    if unapplied:
        check.problems.append(f"{len(unapplied)} broker fill increment(s) cannot be applied to the local ledger")
        check.status = STATUS_LEDGER_MISMATCH
    check.held, check.covered = view.held, view.covered
    if view.held < 0:
        check.problems.append("the entry sold more than it bought")
        check.status = "POSITION_MISMATCH"
    if _check_entry_tree(view.tree, plan):
        check.problems.append("entry order does not match its plan")
        check.status = "BROKER_ORDER_MISMATCH"
    if _exit_active(conn, view):
        # The exit owns the stop until it ends (A4 option 2); not a new incident.
        check.problems.append("exit in progress")
        return
    if view.held > view.covered:
        check.problems.append("held shares not covered by a working stop")
        check.status = STATUS_COVERAGE_GAP
    if any(order["broker_state"] in _WORKING for order in view.sells
           if order["order_type"] != "STOP" and order["broker_order_id"] not in
           {stop["broker_order_id"] for stop in view.stops}):
        check.problems.append("a SELL is still working")
    if view.held <= 0:
        dead_parent = view.tree["broker_state"] in _TERMINAL
        seen: set[str] = set()
        for order in [*view.stops, *view.tree["legs"]]:
            if order["broker_order_id"] in seen:
                continue
            seen.add(order["broker_order_id"])
            if order["broker_state"] in _WORKING or (order["broker_state"] == "held" and dead_parent):
                check.orphans.append(order)
    elif view.covered > view.held:
        check.problems.append("working stops exceed the shares held (over-covered)")
        check.status = check.status or STATUS_ORPHAN_ORDER


def _passing(conn, *, config, book_id: str, scope: str, intent_id: str | None, fingerprint: str, now: datetime,
             status: str, details: dict) -> None:
    record = {
        "reconciliation_id": eb._digest("per_", [book_id, scope, status, now.isoformat()], 40),
        "book_id": book_id, "paper_order_intent_id": intent_id, "client_order_id": scope,
        "account_fingerprint": fingerprint, "status": status, "statuses": (status,), "details": details,
        "critical": 0, "created_at": now.isoformat(), "policy_version": ATTACHED_POLICY_VERSION,
        "config_hash": config.config_hash,
    }
    with eb._fenced_or_plain_write(conn, None):
        repo.save_external_reconciliation(conn, record, commit=False)


# ---------------------------------------------------------------------------
# Broker fills (read by the D19 soak report)
# ---------------------------------------------------------------------------


def _fill_time(order: dict) -> datetime | None:
    """When an order's newest fill increment executed, or None when the order no longer shows it.

    The broker's `filled_at` (set once the order is filled) is authoritative. A still-working order's
    `updated_at` moves with each fill, so it stands for the latest one. An order that ended unfilled or partly
    filled (cancelled, expired, replaced) moved `updated_at` at that end, which may be a later session than
    its executions: that time is used only when the order was submitted on the same market date it ended, so
    every execution fell on that date."""
    if order.get("filled_at"):
        return _parse_ts(order["filled_at"])
    updated = _parse_ts(order["updated_at"])
    if order["broker_state"] in _WORKING:
        return updated
    if _session_of(_parse_ts(order["submitted_at"])) == _session_of(updated):
        return updated
    return None


def _first_session_from(moment: datetime) -> date:
    """The first regular session in which an execution at or after `moment` could happen."""
    day = _session_of(moment)
    if is_trading_day(day) and moment < regular_session_close(day):
        return day
    return next_trading_session(day)


def _increment_in_one_session(order: dict, rows: list, *, delta: Decimal, filled_at: datetime) -> bool:
    """Whether every execution in an unrecorded increment fell in `filled_at`'s session.

    Alpaca reports one cumulative quantity and average price per order, so an increment that spans sessions
    cannot be split back into its executions. Its executions happened after the order was submitted, or after
    the pass that recorded the previous increment (which saw the cumulative quantity without them); when the
    first session that could follow that point is `filled_at`'s, they all fell in it. A single share is one
    execution."""
    if delta == 1:
        return True
    if rows:
        since = max(_parse_ts(row["created_at"]) for row in rows)
    else:
        since = _parse_ts(order["submitted_at"])
    return _first_session_from(since) == _session_of(filled_at)


def record_broker_fills(
    conn, lease, *, view: EntryView, fingerprint: str, now: datetime, unrecoverable: list[dict] | None = None,
    ledger_mismatches: list[dict] | None = None,
) -> list[dict]:
    """Append each new broker fill of an entry's orders (the BUY parent, its
    stop legs, re-placed stops, exits and correctives) to
    `paper_external_broker_fills`, keyed to the entry's intent. Alpaca
    reports cumulative quantity and average price per order; each new row is
    the increment since the last recorded one (idempotent: the row id is the
    order id and its cumulative quantity). This is the evidence the D19 soak
    report reads. In the same write, each increment is applied to the local
    book ledger (`_apply_fill_to_ledger`): positions, cash and the entry's
    reservation follow the broker, so the local signal exit, time stop and
    drawdown breaker see broker-held positions. An increment the ledger cannot
    take is not recorded and is appended to `ledger_mismatches`.

    Fill times come from `_fill_time`. An increment whose execution time the broker no longer shows, or whose
    executions may span more than one session (`_increment_in_one_session`), is not recorded with a guessed time (the soak report would date it to the wrong session): it is appended to
    `unrecoverable` for the caller to record as a critical reconciliation, and the pass goes on."""
    plan = view.plan
    book_id = plan.intent["book_id"]
    orders: dict[str, dict] = {view.tree["broker_order_id"]: view.tree}
    for order in view.sells:
        orders.setdefault(order["broker_order_id"], order)
    recorded = []
    for broker_order_id, order in orders.items():
        cumulative = int(order["filled_quantity"])
        if cumulative <= 0 or order["average_fill_price"] is None:
            continue
        rows = conn.execute(
            "SELECT quantity, price, created_at FROM paper_external_broker_fills"
            " WHERE book_id = ? AND broker_order_id = ?",
            (book_id, broker_order_id),
        ).fetchall()
        prior_quantity = sum((Decimal(row["quantity"]) for row in rows), Decimal("0"))
        prior_notional = sum((Decimal(row["quantity"]) * Decimal(row["price"]) for row in rows), Decimal("0"))
        delta = Decimal(cumulative) - prior_quantity
        if delta <= 0:
            continue
        price = (Decimal(cumulative) * Decimal(order["average_fill_price"]) - prior_notional) / delta
        if price <= 0:
            raise eb.ExternalPaperError("FILL_PRICE_INVALID", "cumulative broker fill notional did not advance")
        try:
            filled_at = _fill_time(order)
            # An increment whose executions may span sessions cannot be dated to one; recording it at the last
            # execution's session would compare earlier executions against the wrong open in the soak report.
            if filled_at is not None and not _increment_in_one_session(order, rows, delta=delta, filled_at=filled_at):
                filled_at = None
        except (ValueError, eb.ExternalPaperError, MarketCalendarError):
            filled_at = None
        if filled_at is None:
            if unrecoverable is not None:
                unrecoverable.append({
                    "broker_order_id": broker_order_id, "client_order_id": order["client_order_id"],
                    "broker_state": order["broker_state"], "unrecorded_quantity": str(delta),
                })
            continue
        record = {
            "external_fill_id": eb._digest("pebf_", [book_id, "attached", broker_order_id, cumulative], 40),
            "book_id": book_id, "paper_order_intent_id": plan.intent["paper_order_intent_id"],
            "client_order_id": order["client_order_id"], "broker_order_id": broker_order_id,
            "account_fingerprint": fingerprint, "symbol": order["symbol"], "side": order["side"],
            "quantity": delta, "price": price.quantize(Decimal("0.000001")),
            "filled_at": min(filled_at, now).isoformat(), "payload_hash": plan.payload_hash,
            "created_at": now.isoformat(),
        }
        # The evidence row and its ledger effect commit together or not at all: a fill the ledger cannot take
        # (a SELL of shares it never saw bought) rolls back its evidence row too, so the next pass retries it.
        # That is reported, never raised: fill bookkeeping must not stop the caller's stop-coverage checks.
        try:
            with eb._fenced_or_plain_write(conn, lease):
                if repo.save_external_broker_fill(conn, record, commit=False):
                    _apply_fill_to_ledger(conn, plan=plan, order=order, record=record)
                    recorded.append(record)
        except eb.ExternalPaperError as exc:
            if exc.code != "LEDGER_POSITION_MISMATCH":
                raise
            if ledger_mismatches is not None:
                ledger_mismatches.append({
                    "broker_order_id": broker_order_id, "client_order_id": order["client_order_id"],
                    "side": order["side"], "unapplied_quantity": str(delta), "message": exc.message[:200],
                })
    return recorded


def local_fill_id(external_fill_id: str) -> str:
    return f"external:{external_fill_id}"


def _apply_fill_to_ledger(conn, *, plan: EntryPlan, order: dict, record: dict) -> None:
    """Apply one recorded broker fill increment to the local book (inside the caller's write).

    BUY (the entry parent): a lot and position at the broker price, the cost settled from cash, and the
    entry's cash reservation released by that cost. Every SELL the entry produced (stop leg, re-placed stop,
    exit, corrective) is keyed to the entry's intent, closes lots first in first out, and settles its proceeds.
    Alpaca paper charges no commission and the price is the broker's own, so there are no fees or modelled
    slippage. A SELL the local position cannot cover raises: the ledger never goes short."""
    book_id = plan.intent["book_id"]
    intent_id = plan.intent["paper_order_intent_id"]
    fill_id = local_fill_id(record["external_fill_id"])
    if repo.fill_exists(conn, book_id, fill_id):
        return
    quantity, price = Decimal(record["quantity"]), Decimal(record["price"])
    filled_at = _parse_ts(record["filled_at"])
    reference = order.get("limit_price") or order.get("stop_price") or price
    repo.save_fill(conn, {
        "book_id": book_id, "fill_id": fill_id, "paper_order_intent_id": intent_id, "symbol": record["symbol"],
        "side": record["side"], "simulated_market_price": price, "limit_price": Decimal(str(reference)),
        "fill_quantity": quantity, "fill_price": price, "fees_usd": Decimal("0"), "slippage_usd": Decimal("0"),
        "fill_timestamp": filled_at, "simulation_rule_version": ATTACHED_LEDGER_FILL_RULE_VERSION,
    }, commit=False)
    if record["side"] == "BUY":
        positions.apply_buy_fill(conn, book_id, record["symbol"], fill_id, quantity, price, filled_at, commit=False)
        cash_ledger.settle_buy(conn, book_id, fill_id, quantity * price, Decimal("0"), Decimal("0"), filled_at,
                               commit=False)
        cash_ledger.release_settled_buy_reservation(conn, book_id, intent_id, fill_id, quantity * price, filled_at,
                                                    commit=False)
        return
    try:
        positions.apply_sell_fill(conn, book_id, record["symbol"], fill_id, quantity, price, filled_at,
                                  commit=False)
    except positions.InsufficientPositionError as exc:
        raise eb.ExternalPaperError(
            "LEDGER_POSITION_MISMATCH", f"broker SELL fill cannot be applied to the local book: {exc}",
        ) from exc
    cash_ledger.settle_sell(conn, book_id, fill_id, quantity * price, Decimal("0"), Decimal("0"), filled_at,
                            commit=False)


def release_terminal_entry_reservation(conn, lease, *, plan: EntryPlan, now: datetime) -> bool:
    """Release what remains of an entry's cash reservation once its BUY can fill no more.

    The book reserved the intent's full notional; a one-share entry, a partial fill or a cancel leaves the rest
    reserved, which would shrink available cash for good. Idempotent (a stable release key)."""
    with eb._fenced_or_plain_write(conn, lease):
        return cash_ledger.release_remaining_buy_reservation(
            conn, plan.intent["book_id"], plan.intent["paper_order_intent_id"], now,
            release_event_id="attached-entry-terminal", commit=False,
        )

"""What each strategy already holds or has pending in a paper book, read from the book's own records.

Feeds `allocation.AllocationInputs`: planned open risk, committed notional and symbol ownership. Open
lots and BUY intents that can still fill both count, so two signals evaluated one after the other in a cycle
see each other (the first one's intent is committed before the second is evaluated). A BUY working at a
broker (the attached-order book) counts like a local pending one, less any shares already filled.

A lot with no strategy link, for example from the generic paper workflow, has no stop on record: its
whole cost counts as at risk and the symbol is owned by no single strategy, so no strategy may add to it.
Ownership ends when the lots are closed and the pending intent is gone; the cycle's own reconciliation
gate (entries need a MATCHED book) is what makes "closed" mean "closed and reconciled".
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal

from .allocation import UNATTRIBUTED_OWNER, AllocationInputs, AllocationLimits, planned_risk

logger = logging.getLogger(__name__)

ZERO = Decimal("0")

# Intent statuses after which a BUY can fill no more. Every other status, including the broker states the
# attached-order manager records (SUBMITTED, PARTIALLY_FILLED, CANCEL_REQUESTED), is still pending exposure.
# Listing the terminal ones fails closed: a status not named here keeps counting.
TERMINAL_BUY_STATUSES = frozenset({"FILLED", "CANCELLED", "REJECTED", "EXPIRED"})


@dataclass(frozen=True)
class UnfilledBuy:
    """The part of a non-terminal BUY intent that can still fill: no lot reflects it yet."""

    paper_order_intent_id: str
    symbol: str
    quantity: Decimal
    limit_price: Decimal
    notional_usd: Decimal
    strategy_id: str | None
    allocation_stop: str | None


def unfilled_buys(conn, book_id: str) -> list[UnfilledBuy]:
    """Every BUY that can still fill, local (`PENDING_SUBMISSION`) or working at a broker, reduced by its
    filled shares. Those shares are already lots, so counting them again would double the exposure.

    Fills are matched on side as well as intent, because an attached entry's stop and exit SELLs are keyed to
    the entry's own intent."""
    filled: dict[str, Decimal] = {}
    for row in conn.execute(
        "SELECT paper_order_intent_id, fill_quantity FROM paper_book_fills WHERE book_id = ? AND side = 'BUY'",
        (book_id,),
    ):
        intent_id = row["paper_order_intent_id"]
        filled[intent_id] = filled.get(intent_id, ZERO) + Decimal(row["fill_quantity"])
    rows = conn.execute(
        "SELECT o.paper_order_intent_id, o.symbol, o.status, o.quantity, o.limit_price, o.notional_usd, "
        "k.strategy_id, k.allocation_stop "
        "FROM paper_book_orders o "
        "LEFT JOIN paper_book_strategy_links k "
        "  ON k.book_id = o.book_id AND k.paper_order_intent_id = o.paper_order_intent_id "
        "WHERE o.book_id = ? AND o.side = 'BUY' ORDER BY o.created_at, o.paper_order_intent_id",
        (book_id,),
    ).fetchall()
    result = []
    for order in rows:
        if order["status"] in TERMINAL_BUY_STATUSES:
            continue
        quantity = Decimal(order["quantity"])
        remaining = quantity - filled.get(order["paper_order_intent_id"], ZERO)
        if remaining <= 0:
            continue
        notional = Decimal(order["notional_usd"])
        result.append(UnfilledBuy(
            paper_order_intent_id=order["paper_order_intent_id"], symbol=order["symbol"], quantity=remaining,
            limit_price=Decimal(order["limit_price"]),
            notional_usd=notional if remaining == quantity else notional * remaining / quantity,
            strategy_id=order["strategy_id"], allocation_stop=order["allocation_stop"],
        ))
    return result


@dataclass
class BookExposure:
    book_planned_open_risk_usd: Decimal = ZERO
    strategy_planned_open_risk_usd: dict[str, Decimal] = field(default_factory=dict)
    strategy_committed_notional_usd: dict[str, Decimal] = field(default_factory=dict)
    _symbol_owners: dict[str, set[str]] = field(default_factory=dict)

    def _add(self, *, owner: str, symbol: str, risk: Decimal, notional: Decimal) -> None:
        self.book_planned_open_risk_usd += risk
        self.strategy_planned_open_risk_usd[owner] = self.strategy_planned_open_risk_usd.get(owner, ZERO) + risk
        self.strategy_committed_notional_usd[owner] = self.strategy_committed_notional_usd.get(owner, ZERO) + notional
        self._symbol_owners.setdefault(symbol, set()).add(owner)

    def owner_of(self, symbol: str) -> str | None:
        owners = self._symbol_owners.get(symbol)
        if not owners:
            return None
        return next(iter(owners)) if len(owners) == 1 else UNATTRIBUTED_OWNER

    def inputs_for(
        self, *, strategy_id: str, symbol: str, stop: Decimal, limits: AllocationLimits,
        capital_budget_usd: Decimal | None, risk_budget_fraction: Decimal | None,
    ) -> AllocationInputs:
        return AllocationInputs(
            strategy_id=strategy_id, stop=stop, limits=limits,
            book_planned_open_risk_usd=self.book_planned_open_risk_usd,
            strategy_planned_open_risk_usd=self.strategy_planned_open_risk_usd.get(strategy_id, ZERO),
            strategy_committed_notional_usd=self.strategy_committed_notional_usd.get(strategy_id, ZERO),
            symbol_owner=self.owner_of(symbol),
            strategy_capital_budget_usd=capital_budget_usd, strategy_risk_budget_fraction=risk_budget_fraction,
        )


def _planned_risk(
    allocation_stop: str | None, quantity: Decimal, entry: Decimal, notional: Decimal,
) -> Decimal:
    """Planned risk at the stop frozen when the exposure was approved. Rows from before `allocation_stop`
    was recorded have no approval-time tick on record (nothing persists it), so any tick we chose now could
    later be shrunk to understate the risk. They are counted as fully at risk, like a lot with no stop on
    record, until they close."""
    if allocation_stop is None:
        logger.warning(
            "strategy exposure from before allocation_stop was recorded is counted at its full notional (%s); "
            "new entries may be rejected on the risk budget until it closes", notional,
        )
        return notional
    return planned_risk(quantity, entry, Decimal(allocation_stop))


def read_book_exposure(conn, book_id: str) -> BookExposure:
    """Existing exposure is risked at the stop frozen when it was approved (`allocation_stop`), so changing
    `allocation.tick_size` later cannot shrink it. Exposure without one (links from before that column
    existed) counts its whole notional as at risk, independent of any current setting."""
    exposure = BookExposure()

    lots = conn.execute(
        "SELECT l.symbol, l.quantity, l.remaining_quantity, l.cost_basis_usd, k.strategy_id, k.strategy_stop, "
        "k.allocation_stop "
        "FROM paper_book_position_lots l "
        "JOIN paper_book_fills f ON f.book_id = l.book_id AND f.fill_id = l.opening_fill_id "
        "LEFT JOIN paper_book_strategy_links k "
        "  ON k.book_id = f.book_id AND k.paper_order_intent_id = f.paper_order_intent_id "
        "WHERE l.book_id = ? AND l.remaining_quantity > '0'",
        (book_id,),
    ).fetchall()
    for lot in lots:
        remaining, original = Decimal(lot["remaining_quantity"]), Decimal(lot["quantity"])
        if remaining <= 0:
            continue  # the SQL comparison is textual; the decimal check is the real one
        unit_cost = Decimal(lot["cost_basis_usd"]) / original
        notional = unit_cost * remaining
        if lot["strategy_id"] is None:
            exposure._add(owner=UNATTRIBUTED_OWNER, symbol=lot["symbol"], risk=notional, notional=notional)
        else:
            exposure._add(
                owner=lot["strategy_id"], symbol=lot["symbol"], notional=notional,
                risk=_planned_risk(lot["allocation_stop"], remaining, unit_cost, notional),
            )

    for order in unfilled_buys(conn, book_id):
        if order.strategy_id is None:
            exposure._add(owner=UNATTRIBUTED_OWNER, symbol=order.symbol, risk=order.notional_usd,
                          notional=order.notional_usd)
        else:
            exposure._add(
                owner=order.strategy_id, symbol=order.symbol, notional=order.notional_usd,
                risk=_planned_risk(order.allocation_stop, order.quantity, order.limit_price, order.notional_usd),
            )
    return exposure

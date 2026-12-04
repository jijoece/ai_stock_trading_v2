"""Leg-aware reconciliation of the volatile_swing attached-order book (docs/volatile-swing-plan.md Step 6B.3).

Driven through the real paper-runtime dispatcher and deterministic gateway in process (the harness of
`test_attached_order_manager.py`). No network, no credentials, no subprocess.
"""
from __future__ import annotations

from decimal import Decimal

from tests.unit.test_attached_order_manager import (  # noqa: F401  (h is a fixture)
    BOOK, IN_SESSION, Harness, _filled, h, seed_intent,
)
from trading_research.paper_books import attached_order_manager as manager
from trading_research.storage import paper_books_repositories as repo


def reconcile(h):
    return manager.reconcile_attached_orders(h.conn, **h.kwargs())


def entry_scope(report):
    return next(scope for scope in report["scopes"] if "-e-" in scope["client_order_id"])


def book_scope(report):
    return next(scope for scope in report["scopes"] if scope["client_order_id"] == manager.book_reconcile_scope(BOOK))


def latest(h, scope) -> dict:
    rows = repo.list_external_reconciliations(h.conn, BOOK, scope)
    return rows[-1] if rows else {}


def fills(h):
    return [dict(row) for row in h.conn.execute(
        "SELECT * FROM paper_external_broker_fills WHERE book_id = ? ORDER BY rowid", (BOOK,))]


def test_covered_position_reconciles_without_any_critical_row(h):
    _filled(h)
    report = reconcile(h)
    assert report["consistent"] is True
    scope = entry_scope(report)
    assert (scope["held"], scope["covered"], scope["critical"]) == (1, 1, False)
    assert report["positions"] == {"VOLA": 1}
    assert repo.list_external_reconciliations(h.conn, BOOK) == []
    assert not h.blocked()


def test_stop_legs_are_read_through_their_parent(h):
    _filled(h)
    calls = []
    original = h.client.get_order_with_legs

    def spy(book_id, **kwargs):
        calls.append(kwargs)
        return original(book_id, **kwargs)

    h.client.get_order_with_legs = spy
    reconcile(h)
    # One tree read by the entry's client id carries the leg; the leg is never looked up on its own.
    assert calls and all("client_order_id" in call and "-e-" in call["client_order_id"] for call in calls)


def test_uncovered_shares_become_a_critical_coverage_gap_that_halts_entries(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False, policy="HELD_UNTIL_COMPLETE")
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    report = reconcile(h)
    scope = entry_scope(report)
    assert scope["status"] == manager.STATUS_COVERAGE_GAP and scope["critical"] is True
    assert latest(h, scope["client_order_id"])["status"] == manager.STATUS_COVERAGE_GAP
    assert any("CRITICAL_RECONCILIATION_ACTIVE" in reason for reason in h.blocked())
    # Re-running does not stack a duplicate incident row.
    reconcile(h)
    assert len(repo.list_external_reconciliations(h.conn, BOOK, scope["client_order_id"])) == 1


def test_grace_read_lets_a_leg_activate_just_after_the_fill(h):
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.leg().state = "held"           # Alpaca shows the leg held for a moment after the parent fills
    original = h.client.get_order_with_legs
    reads = {"n": 0}

    def activating(book_id, **kwargs):
        reads["n"] += 1
        if reads["n"] == 2:
            h.leg().state = "new"    # ...and active on the next read
        return original(book_id, **kwargs)

    h.client.get_order_with_legs = activating
    report = reconcile(h)
    assert entry_scope(report)["covered"] == 1 and report["consistent"] is True


def test_untracked_broker_position_is_a_book_level_mismatch_until_it_is_gone(h):
    _filled(h)
    h.gateway._apply_position("OTHER", "BUY", 2, "10.00")
    report = reconcile(h)
    scope = book_scope(report)
    assert scope["critical"] is True and scope["status"] == "POSITION_MISMATCH"
    assert latest(h, scope["client_order_id"])["critical"] == 1
    assert h.blocked()
    reconcile(h)  # same mismatch: no duplicate row
    assert len(repo.list_external_reconciliations(h.conn, BOOK, scope["client_order_id"])) == 1
    h.gateway._apply_position("OTHER", "SELL", 2, "10.00")
    report = reconcile(h)
    assert book_scope(report)["cleared"] is True
    assert latest(h, scope["client_order_id"])["status"] == manager.STATUS_RECONCILED
    assert not h.blocked()


def test_orphan_stop_of_a_closed_reconciled_position_is_cancelled(h):
    _filled(h)
    h.exit()
    (sell,) = h.orders("MARKET")
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    h.exit()
    h.leg().state = "new"            # a stale stop still working after the position closed
    report = reconcile(h)
    scope = entry_scope(report)
    assert scope["orphans_cancelled"] == [h.leg().broker_order_id] and scope["cleared"] is True
    assert h.leg().state == "canceled"
    assert latest(h, scope["client_order_id"])["status"] == manager.STATUS_ORPHANS_CANCELLED
    assert not h.blocked()


def test_orphan_is_not_cancelled_while_the_symbol_position_is_unreconciled(h):
    _filled(h)
    h.exit()
    (sell,) = h.orders("MARKET")
    h.gateway.fill_attached(sell.broker_order_id, quantity=1, price="51.00")
    h.exit()
    h.leg().state = "new"
    h.gateway._apply_position("VOLA", "BUY", 1, "50.00")   # shares nobody tracks
    report = reconcile(h)
    scope = entry_scope(report)
    assert h.leg().state == "new"    # never cancel a stop that may protect real shares
    assert scope["status"] == manager.STATUS_ORPHAN_ORDER and scope["critical"] is True
    assert book_scope(report)["status"] == "POSITION_MISMATCH"
    assert h.blocked()


def test_exit_in_progress_is_not_a_new_incident(h):
    _filled(h)
    h.exit()                          # stop cancelled, SELL working
    report = reconcile(h)
    scope = entry_scope(report)
    assert scope["problems"] == ["exit in progress"] and scope["critical"] is False
    assert latest(h, scope["client_order_id"]) == {}


def test_manage_and_reconcile_record_each_broker_fill_once_as_increments(tmp_path, monkeypatch):
    h = Harness(tmp_path, monkeypatch, one_share=False)
    seed_intent(h.conn)
    h.submit()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=1, price="50.00")
    h.manage()
    h.gateway.fill_attached(h.parent().broker_order_id, quantity=2, price="50.03")
    h.manage()
    reconcile(h)
    h.clock.now = IN_SESSION
    h.gateway.trigger_stop(h.leg().broker_order_id, price="44.90")
    reconcile(h)
    rows = fills(h)
    assert [(row["side"], row["quantity"], Decimal(row["price"])) for row in rows] == [
        ("BUY", "1", Decimal("50.00")), ("BUY", "2", Decimal("50.03")), ("SELL", "3", Decimal("44.90")),
    ]
    assert {row["paper_order_intent_id"] for row in rows} == {"intent-1"}

"""Admission on the attached-order volatile_swing book counts entries still working at the broker
(docs/volatile-swing-plan.md Step 6B, PR 48 review).

Once the order manager submits an attached entry, it records the broker's state on the intent: `SUBMITTED`,
`PARTIALLY_FILLED` or `CANCEL_REQUESTED` while the order can still fill. Those entries are pending exposure
exactly like a `PENDING_SUBMISSION` one. The one-entry-per-symbol check, the pending position count, the
symbol's pending notional and the book's strategy exposure all have to see them. Otherwise the next close
could approve a second entry for the same symbol, or push past the position and risk limits. A partly
filled entry counts only its unfilled remainder, because its filled shares are already a lot.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from tests.unit.test_volatile_swing_attached_lifecycle import _pending_entry, _start_attached
from tests.unit.test_volatile_swing_paper_exits import _ENTRY, BOOK, SYMBOL, _day, _Paper, _Path, _signal
from trading_research.analysis.screener import ScreeningResult
from trading_research.backtesting.fixture_history import FIXTURE_PROVIDER
from trading_research.backtesting.signal_replay import ReplayEvaluation
from trading_research.evaluation.market_calendar import regular_session_close
from trading_research.forward_testing.candidates import build_signal_record
from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import strategy_bridge
from trading_research.paper_books.strategy_exposure import read_book_exposure
from trading_research.storage import paper_books_repositories as pb_repo
from trading_research.storage.strategy_signals_repositories import insert_strategy_signal

NEW_YORK = ZoneInfo("America/New_York")
_WORKING = ("SUBMITTED", "PARTIALLY_FILLED", "CANCEL_REQUESTED")
_TERMINAL = ("FILLED", "CANCELLED", "REJECTED", "EXPIRED")


def _at_broker(paper: _Paper, status: str) -> dict:
    """What the order manager records once the attached entry is at the broker: an external claim and the
    broker's state on the intent."""
    intent = _pending_entry(paper)
    pb_repo.claim_execution_namespace(paper.conn, BOOK, intent["paper_order_intent_id"],
                                      pb_repo.EXECUTION_NAMESPACE_EXTERNAL, datetime.now(timezone.utc), "op")
    pb_repo.update_order_status(paper.conn, BOOK, intent["paper_order_intent_id"], status)
    return _pending_entry(paper)


def _partial_fill(paper: _Paper, intent: dict, quantity: int) -> None:
    filled_at = datetime.combine(_day(1), time(10, 0), NEW_YORK).astimezone(timezone.utc)
    with paper.conn:
        manager._apply_fill_to_ledger(
            paper.conn, plan=SimpleNamespace(intent=intent),  # type: ignore[arg-type]
            order={"limit_price": intent["limit_price"]},
            record={"external_fill_id": "pebf_partial", "symbol": SYMBOL, "side": "BUY", "quantity": str(quantity),
                    "price": intent["limit_price"], "filled_at": filled_at.isoformat()},
        )


def _record_signal_for(paper: _Paper, index: int) -> None:
    """Another ELIGIBLE volatile_swing signal for the same symbol at session `index`'s close."""
    close = regular_session_close(_day(index))
    signal = dataclasses.replace(_signal(), signal_timestamp=close, data_as_of=close)
    record = build_signal_record(
        ReplayEvaluation(session=_day(index), signal=signal, screening=ScreeningResult(
            symbol=SYMBOL, passed=True, gate_results=(), config_hash="p", config_version=1,
            screened_at=close.isoformat(),
        )),
        data_provider=FIXTURE_PROVIDER, snapshot_hash=f"s{index}", screening_profile_hash="p",
        relative_strength_hash="r", input_hash=f"i{index}",
    )
    insert_strategy_signal(paper.conn, record, recorded_at=(close + timedelta(minutes=1)).isoformat())
    paper.conn.commit()


@pytest.mark.parametrize("status", ["SUBMITTED", "CANCEL_REQUESTED"])
def test_the_next_close_approves_no_second_entry_while_the_first_still_works_at_the_broker(tmp_path, status):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, _ENTRY]))
    _start_attached(paper)
    _at_broker(paper, status)
    _record_signal_for(paper, 1)

    report = paper.cycle(1)

    assert report["entries"]["outcome_counts"] == {strategy_bridge.OUTCOME_SKIPPED_SYMBOL_HELD: 1}, report
    assert len([o for o in pb_repo.list_order_intents(paper.conn, BOOK) if o["side"] == "BUY"]) == 1


@pytest.mark.parametrize("status", _WORKING)
def test_a_working_broker_entry_counts_as_pending_exposure(tmp_path, status):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY]))
    _start_attached(paper)
    pending = read_book_exposure(paper.conn, BOOK)
    intent = _at_broker(paper, status)

    assert strategy_bridge._holds_or_awaits(paper.conn, BOOK, SYMBOL)
    assert strategy_bridge._pending_new_position_count(paper.conn, BOOK) == 1
    assert strategy_bridge._pending_symbol_notional(paper.conn, BOOK, SYMBOL) == Decimal(intent["notional_usd"])
    exposure = read_book_exposure(paper.conn, BOOK)
    assert exposure == pending, "a submitted entry is the same exposure it was while pending submission"
    assert exposure.owner_of(SYMBOL) == "volatile_swing"


def test_a_partly_filled_entry_counts_only_its_unfilled_remainder(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY]))
    _start_attached(paper)
    before = read_book_exposure(paper.conn, BOOK)
    intent = _at_broker(paper, "PARTIALLY_FILLED")
    quantity = Decimal(intent["quantity"])
    assert quantity > 1, "the fixture sizes the entry above one share"
    _partial_fill(paper, intent, 1)

    remainder = Decimal(intent["notional_usd"]) * (quantity - 1) / quantity
    assert strategy_bridge._pending_symbol_notional(paper.conn, BOOK, SYMBOL) == remainder
    assert strategy_bridge._pending_new_position_count(paper.conn, BOOK) == 0, "the symbol is already held"
    assert strategy_bridge._holds_or_awaits(paper.conn, BOOK, SYMBOL)
    after = read_book_exposure(paper.conn, BOOK)
    # The filled share is now a lot at the same price and stop, so the total is unchanged: nothing is
    # counted twice and nothing is dropped.
    assert after.strategy_committed_notional_usd == before.strategy_committed_notional_usd
    assert after.book_planned_open_risk_usd == before.book_planned_open_risk_usd


@pytest.mark.parametrize("status", _TERMINAL)
def test_a_terminal_unfilled_entry_is_no_longer_pending(tmp_path, status):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY]))
    _start_attached(paper)
    _at_broker(paper, status)

    assert not strategy_bridge._holds_or_awaits(paper.conn, BOOK, SYMBOL)
    assert strategy_bridge._pending_new_position_count(paper.conn, BOOK) == 0
    assert strategy_bridge._pending_symbol_notional(paper.conn, BOOK, SYMBOL) == 0
    assert read_book_exposure(paper.conn, BOOK).owner_of(SYMBOL) is None

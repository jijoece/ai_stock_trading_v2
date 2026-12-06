"""The volatile_swing paper lifecycle on a book whose orders are broker-held attached orders
(docs/volatile-swing-plan.md Step 6B).

The lifecycle neither fills nor sells for such a book: entries the order manager has not taken expire after
their submission window, a stop exit is left to the broker's resting GTC stop, and signal and time exits are
recorded for the manager's exit pass. Offline: the `test_volatile_swing_paper_exits.py` fixture paths, with the
broker's entry fill applied to the ledger the way the order manager's fill bridge applies it.
"""
from __future__ import annotations

import dataclasses
from datetime import datetime, time, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from tests.unit.test_volatile_swing_paper_exits import (
    _ENTRY,
    BOOK,
    SCENARIOS,
    SYMBOL,
    _day,
    _Paper,
    _Path,
    _signal,
)
import pytest

from trading_research.paper_books import attached_order_manager as manager
from trading_research.paper_books import cash_ledger
from trading_research.paper_books.config import AttachedOrdersSection
from trading_research.research.experiment_policy import BASELINE_ONLY
from trading_research.paper_books.strategy_bridge import StrategyBridgeError, validate_strategy_cycle_config
from trading_research.storage import paper_books_repositories as pb_repo

NEW_YORK = ZoneInfo("America/New_York")


def _attached(paper: _Paper) -> None:
    external = dataclasses.replace(
        paper.cfg.external_broker, enabled=True, enabled_book_ids=(BOOK,), allow_order_submission=True,
        attached_orders=AttachedOrdersSection(enabled=True, overnight_gtc_evidence_path="evidence.json"),
    )
    paper.cfg = dataclasses.replace(paper.cfg, external_broker=external)


def _start_attached(paper: _Paper) -> None:
    """The book is in attached mode before the signal becomes an intent, as at stage 6."""
    _attached(paper)
    paper.start()
    intent = _pending_entry(paper)
    assert pb_repo.load_execution_namespace_claim(paper.conn, BOOK, intent["paper_order_intent_id"]) is None, (
        "the order manager claims the intent when it submits it; a local claim would refuse that"
    )


def _pending_entry(paper: _Paper) -> dict:
    (intent,) = [o for o in pb_repo.list_order_intents(paper.conn, BOOK) if o["side"] == "BUY"]
    return intent


def _broker_entry_fill(paper: _Paper, price: str = "99.5") -> None:
    """What the order manager does when the entry fills at the broker: it claims the intent for external
    execution, marks it filled and applies the fill through the ledger bridge."""
    intent = _pending_entry(paper)
    filled_at = datetime.combine(_day(1), time(10, 0), NEW_YORK).astimezone(timezone.utc)
    pb_repo.claim_execution_namespace(paper.conn, BOOK, intent["paper_order_intent_id"],
                                      pb_repo.EXECUTION_NAMESPACE_EXTERNAL, filled_at, "op")
    pb_repo.update_order_status(paper.conn, BOOK, intent["paper_order_intent_id"], "FILLED")
    with paper.conn:
        manager._apply_fill_to_ledger(
            paper.conn, plan=SimpleNamespace(intent=intent),  # type: ignore[arg-type]
            order={"limit_price": intent["limit_price"]},
            record={"external_fill_id": "pebf_test", "symbol": SYMBOL, "side": "BUY", "quantity": "1",
                    "price": price, "filled_at": filled_at.isoformat()},
        )
    manager.release_terminal_entry_reservation(
        paper.conn, None, plan=SimpleNamespace(intent=intent), now=filled_at,  # type: ignore[arg-type]
    )


def _decisions(paper: _Paper) -> list[str]:
    return [d["decision"] for d in pb_repo.list_exit_decisions(paper.conn, BOOK, SYMBOL)]


def _actionable(paper: _Paper) -> tuple[str, str] | None:
    """The decision the exit pass would act on now, and the A4 exit reason it becomes."""
    intent = _pending_entry(paper)
    _held, first_fill = manager._ledger_held(paper.conn, BOOK, intent["paper_order_intent_id"])
    assert first_fill is not None
    decision = manager._latest_exit_decision(paper.conn, book_id=BOOK, symbol=SYMBOL, since=first_fill)
    if decision is None:
        return None
    return decision["decision"], manager._EXIT_REASON_FOR_DECISION[decision["decision"]]


def _assert_nothing_sold(paper: _Paper) -> None:
    assert paper.fills("SELL") == []
    assert [o for o in pb_repo.list_order_intents(paper.conn, BOOK) if o["side"] == "SELL"] == []
    assert paper.conn.execute("SELECT COUNT(*) FROM paper_external_submission_queue").fetchone()[0] == 0
    assert paper.held()


def test_only_the_dedicated_volatile_swing_cycle_may_run_on_an_external_book(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY]))
    _attached(paper)
    assert validate_strategy_cycle_config(paper.cfg, BASELINE_ONLY, strategy_ids=("volatile_swing",)) == BOOK
    for strategy_ids in (None, ("pullback_trend",), ("volatile_swing", "pullback_trend")):
        with pytest.raises(StrategyBridgeError, match="enabled for external submission"):
            validate_strategy_cycle_config(paper.cfg, BASELINE_ONLY, strategy_ids=strategy_ids)
    manual = dataclasses.replace(paper.cfg, external_broker=dataclasses.replace(
        paper.cfg.external_broker, attached_orders=AttachedOrdersSection(enabled=False)))
    with pytest.raises(StrategyBridgeError, match="enabled for external submission"):
        validate_strategy_cycle_config(manual, BASELINE_ONLY, strategy_ids=("volatile_swing",))


def test_an_entry_the_manager_never_submitted_expires_and_frees_its_cash(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, _ENTRY]))
    _start_attached(paper)
    intent = _pending_entry(paper)
    assert cash_ledger.remaining_buy_reservation(paper.conn, BOOK, intent["paper_order_intent_id"]) > 0
    paper.cycle(1)
    assert _pending_entry(paper)["status"] == "EXPIRED"
    assert cash_ledger.remaining_buy_reservation(paper.conn, BOOK, intent["paper_order_intent_id"]) == 0
    assert paper.fills("BUY") == []


def test_an_entry_at_the_broker_is_never_filled_or_expired_locally(tmp_path):
    paper = _Paper(tmp_path, _signal(), _Path([_ENTRY, _ENTRY, _ENTRY]))
    _start_attached(paper)
    intent = _pending_entry(paper)
    pb_repo.claim_execution_namespace(paper.conn, BOOK, intent["paper_order_intent_id"],
                                      pb_repo.EXECUTION_NAMESPACE_EXTERNAL, datetime.now(timezone.utc), "op")
    for index in (1, 2, 3):
        paper.cycle(index)
    assert _pending_entry(paper)["status"] == "PENDING_SUBMISSION"
    assert paper.fills("BUY") == []


def test_a_stop_exit_is_left_to_the_broker_held_stop(tmp_path):
    setup, level, path, exit_index, _reason = SCENARIOS["stop_intraday"]
    paper = _Paper(tmp_path, _signal(setup, exit_level=level), _Path(path))
    _start_attached(paper)
    _broker_entry_fill(paper)
    for index in range(1, exit_index + 1):
        assert paper.cycle(index)["lifecycle"]["failure_reasons"] == []
    assert _decisions(paper)[-1] == "EXIT_STOP_LOSS"
    _assert_nothing_sold(paper)


def test_a_signal_exit_is_recorded_for_the_exit_pass_and_not_sold_locally(tmp_path):
    setup, level, path, exit_index, _reason = SCENARIOS["signal_sma"]
    paper = _Paper(tmp_path, _signal(setup, exit_level=level), _Path(path))
    _start_attached(paper)
    _broker_entry_fill(paper)
    # The backtest sells at session `exit_index`'s open, so the close before it must already be actionable.
    for index in range(1, exit_index):
        assert paper.cycle(index)["lifecycle"]["failure_reasons"] == []
    assert _decisions(paper)[-1] == "SIGNAL_EXIT_PENDING"
    assert _actionable(paper) == ("SIGNAL_EXIT_PENDING", "SIGNAL_EXIT")
    paper.cycle(exit_index)  # a missed exit pass: the after-the-fact decision is still actionable
    assert _decisions(paper)[-1] == "EXIT_SIGNAL"
    assert _actionable(paper) == ("EXIT_SIGNAL", "SIGNAL_EXIT")
    _assert_nothing_sold(paper)


def test_a_time_stop_is_recorded_for_the_exit_pass(tmp_path):
    setup, level, path, exit_index, _reason = SCENARIOS["time_stop"]
    paper = _Paper(tmp_path, _signal(setup, exit_level=level), _Path(path))
    _start_attached(paper)
    _broker_entry_fill(paper)
    for index in range(1, exit_index):
        paper.cycle(index)
    assert _decisions(paper)[-1] == "TIME_STOP_PENDING"
    assert _actionable(paper) == ("TIME_STOP_PENDING", "TIME_STOP")
    paper.cycle(exit_index)
    assert _decisions(paper)[-1] == "EXIT_MAX_HOLDING_PERIOD"
    _assert_nothing_sold(paper)
    assert Decimal(pb_repo.load_position(paper.conn, BOOK, SYMBOL)["quantity"]) == 1  # type: ignore[index]

"""volatile_swing stage 5 local paper cycle (docs/volatile-swing-plan.md Step 6A.3, amendment A1).

`run_strategy_paper_cycle` on the strategy's own book: its own paper-books config
(`config/paper_books.volatile_swing.yaml`) and database, so its equity, positions,
sizing limits and breakers are separate from every other book.

* Only `volatile_swing` signals recorded under the current scanner configuration are read, in the
  scanner's own order (`order_candidates`), and a symbol held or pending gets no second entry.
* Sizing is the book's allocation budget: floor(0.75% x equity / (limit - stop)), capped at 10% of
  equity, at most 6 positions with pending entries counted.
* A 10% drawdown pauses new entries (D18); exits keep working. The operator re-enables entries with
  `paper_books.safety_pause.resume`, after which drawdown is measured from the equity at the resume.
* Exits are the backtest's (D9, `paper_books.strategy_exits`): the signal's fixed stop, the setup's signal
  exit at the next session's open and the 5-session time stop; no target, no trailing stop.

Local simulated only: no broker, runtime, scheduler or model module is involved. Research output only;
not financial advice.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path

from ..backtesting.models import BacktestError
from ..config import REPO_ROOT
from ..paper_books.config import PaperBooksConfiguration, load_paper_books_config
from ..paper_books.strategy_bridge import signal_from_row
from ..paper_books.strategy_exits import StrategyExitCosts
from ..strategies.config import load_strategy_config
from ..strategies.contracts import derive_strategy_evaluation_id
from ..strategies.volatile_swing import STRATEGY_ID, order_candidates
from .paper_cycle import DedicatedBook, run_strategy_paper_cycle

DEFAULT_PAPER_BOOKS_CONFIG_PATH = REPO_ROOT / "config" / "paper_books.volatile_swing.yaml"

CAVEATS = (
    "Unvalidated strategy (plan amendment A1): the out-of-sample gate has not been run, and in sample setup A "
    "lost money and setup B never reached 100 trades (docs/volatile-swing-plan.md section 5.1).",
    "Local simulated paper book only; no order reaches any broker. Not financial advice.",
    "Exits follow the backtest's rules on completed daily bars, recorded at the close of the session that ran "
    "them. Entries do not: they fill near the entry session's close, not on its next-session limit, and pay more "
    "slippage. See the parity caveats in docs/runbooks/strategy-paper-testing.md.",
)


def _in_scanner_order(rows: list) -> list:
    signals = [signal_from_row(row) for row in rows]
    rows_by_id = {row["strategy_evaluation_id"]: row for row in rows}
    return [rows_by_id[derive_strategy_evaluation_id(signal)] for signal in order_candidates(signals, len(signals))]


def run_volatile_swing_paper_cycle(
    *, as_of: date, data_source: str, snapshot_path: Path | str | None, conn,
    cfg: PaperBooksConfiguration | None = None, strategy_config_path: Path | str | None = None,
    env: Mapping[str, str] | None = None, now: datetime | None = None, feed: str = "sip",
) -> dict:
    """One closed session on the volatile_swing book: lifecycle first, then that session's entries.

    Needs the global activation stage at 5 or later. The strategy's own mode and stage gate its entries
    only, so open positions are still exited after the operator moves the strategy out of paper mode."""
    cfg = cfg if cfg is not None else load_paper_books_config(DEFAULT_PAPER_BOOKS_CONFIG_PATH)
    settings = load_strategy_config(strategy_config_path).volatile_swing
    if settings is None:
        raise BacktestError("strategy config has no volatile_swing section")
    report = run_strategy_paper_cycle(
        as_of=as_of, data_source=data_source, snapshot_path=snapshot_path, conn=conn, cfg=cfg,
        strategy_config_path=strategy_config_path, env=env, now=now, feed=feed,
        dedicated=DedicatedBook(
            strategy_id=STRATEGY_ID, configuration_hash=settings.configuration_hash, rank=_in_scanner_order,
            exit_costs=StrategyExitCosts(settings.slippage_bps, settings.stop_slippage_multiplier),
        ),
    )
    report["caveats"] = list(CAVEATS)  # the shared cycle's own caveats describe the generic exits
    return report

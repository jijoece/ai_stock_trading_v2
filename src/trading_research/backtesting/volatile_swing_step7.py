"""Step 5 tooling for volatile_swing (docs/volatile-swing-plan.md Step 5): tuning, freeze, run-once ledger.

Research only: no broker, model call or scheduler. The only credentialed operation is the operator's
`fetch` command (an Alpaca market-data GET through `acquire_snapshot`); every other function reads a local
snapshot and local CSV files. Claude never runs the operator commands; the runbook lists them.

It reuses the freeze and run-once ledger helpers of `intraday_gap_step7` (lock, atomic write, committed
revision, reserve/commit) under its own document schemas, and adds:

1. `grid_points("volatile_swing")`: the ten pre-registered configurations of plan 4.4, in a stable order;
2. `run_in_sample_sweep`: runs those ten in sample through a provider clamped to the in-sample end, so no bar
   after that date is ever read;
3. `select_winners`: per setup, the best in-sample Sharpe among configurations with at least 100 trades;
   no qualifying configuration means "no winner" and no freeze template;
4. a frozen-parameters file that the out-of-sample run reads only if it is committed and unmodified, bound by
   SHA-256 to the snapshot (split-adjusted, plus its unadjusted companion that the universe screen's price and
   dollar-volume rules read), the asset and earnings CSVs, the non-grid strategy configuration and the symbol set;
5. `run_out_of_sample`: the single out-of-sample run per setup, guarded by the ledger (a committed setup is
   refused, even for an identical run; a pending one only completes identically).

The ledger guards against accidents and concurrent runs, not against an operator who edits it; the committed
frozen file plus the deterministic run IDs are the audit record.
"""
from __future__ import annotations

import argparse
import dataclasses
import hashlib
import json
import sys
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ..hashing import hash_config
from ..strategies.config import StrategyConfigError, VolatileSwingConfig, load_volatile_swing_config
from ..strategies.earnings_dates import load_earnings_dates
from ..strategies.earnings_surprise import EarningsSurpriseError
from ..analysis.screener import load_screening_config
from .alpaca_history import AlpacaHistoricalDataProvider, read_snapshot
from .intraday_gap_step7 import (
    STATUS_COMMITTED,
    STATUS_PENDING,
    Step7Error,
    _refuse_different,
    commit_run,
    committed_revision,
    file_sha256,
    ledger_lock,
    ledger_path,
    read_ledger,
    reserve_run,
    write_json,
)
from .models import BacktestError, HistoricalBar
from .screening_profile import profile_hash
from .strategy_backtest_runner import _jsonable, acquire_snapshot
from .volatile_swing_baselines import (
    GATE_MIN_TRADES,
    GRID_IDS,
    grid_configuration,
    setup_of_grid_id,
    summarize_backtest,
)
from .volatile_swing_report import (
    DEFAULT_RANDOM_RUNS,
    DEFAULT_RANDOM_SEED,
    PRICE_BASIS_ADJUSTMENT,
    price_basis_snapshot_path,
    price_floor_basis,
    _trading_sessions,
    render_json,
    render_markdown,
    run_configuration,
    run_volatile_swing_report,
)
from .volatile_universe import asset_exclusions, load_asset_meta, screen_universe

STRATEGY_KEY = "volatile_swing"
FROZEN_SCHEMA = "volatile-swing-frozen-parameters/v1"
LEDGER_SCHEMA = "volatile-swing-oos-ledger/v1"
# The run-once ledger is shared behind a strategy key; `volatile_swing_v2` is the v2 holdout.
LEDGER_SCHEMAS = {STRATEGY_KEY: LEDGER_SCHEMA, "volatile_swing_v2": "volatile-swing-v2-holdout-ledger/v1"}
TUNING_SCHEMA = "volatile-swing-tuning/v1"

# Plan section 5: in-sample 2018-01-01..2023-12-31; out-of-sample 2024-01-01 .. the freeze date.
IN_SAMPLE_START = date(2018, 1, 1)
IN_SAMPLE_END = date(2023, 12, 31)
OOS_START = date(2024, 1, 1)
MIN_TRADES = GATE_MIN_TRADES

SUMMARY_JSON_NAME = "volatile-swing-tuning.json"
SUMMARY_MARKDOWN_NAME = "volatile-swing-tuning.md"
TEMPLATE_NAME = "volatile-swing-frozen.template.json"
OOS_REPORT_JSON_NAME = "volatile-swing-oos-report.json"
OOS_REPORT_MARKDOWN_NAME = "volatile-swing-oos-report.md"

# The universe screen's defaults, written out so they are part of the frozen identity.
DEFAULT_UNIVERSE_OPTIONS: dict[str, Any] = {
    "min_price": Decimal("10"), "min_dollar_volume": Decimal("25000000"),
    "min_history": 220, "top_fraction": Decimal("0.20"),
}
BINDING_KEYS = (
    "snapshot_hash", "price_snapshot_hash", "assets_csv_sha256", "earnings_csv_sha256", "strategy_config_sha256",
    "symbols_sha256",
)
BENCHMARK = "SPY"

# Fields the grid varies (plus the derived hash): everything else defines the frozen identity.
GRID_FIELDS = (
    "setup_a_rsi2_entry", "setup_a_exit_sma_days", "setup_b_range_entry_fraction", "setup_b_range_exit",
    "enabled_setups", "configuration_hash",
)

__all__ = [
    "Step7Error", "ledger_path", "file_sha256", "grid_points", "select_winners", "build_tuning_summary",
    "frozen_template", "tuning_markdown", "write_tuning_outputs", "strategy_config_sha256",
    "load_frozen_parameters", "run_in_sample_sweep", "run_out_of_sample", "reserve_oos_run", "reserve_oos_runs", "commit_oos_run",
    "candidate_symbols", "main",
]


# -- grid and winner selection -------------------------------------------------------------------


def grid_points(strategy_key: str = STRATEGY_KEY) -> tuple[str, ...]:
    """The ten pre-registered configurations (plan 4.4: 6 for setup A, 4 for B) in a stable order."""
    if strategy_key != STRATEGY_KEY:
        raise Step7Error("INVALID_ARGUMENT", f"no pre-registered grid for strategy {strategy_key!r}")
    return GRID_IDS


def _dec(value: Any) -> Decimal | None:
    if value is None:
        return None
    try:
        result = Decimal(str(value))
    except InvalidOperation:
        return None
    return result if result.is_finite() else None


def select_winners(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any] | None]:
    """Per setup, the best in-sample Sharpe among configurations with at least `MIN_TRADES` trades.

    A configuration without a Sharpe cannot win, nor can one whose run marked an open position at a
    stale close (`missing_position_bars` absent or non-zero, e.g. a delisted name left open). Ties go to
    more trades, then to grid order. `None` means no configuration of that setup qualified."""
    order = {config_id: index for index, config_id in enumerate(GRID_IDS)}
    winners: dict[str, dict[str, Any] | None] = {"A": None, "B": None}
    best_key: dict[str, tuple] = {}
    for row in rows:
        config_id = row["config_id"]
        sharpe = _dec(row.get("sharpe"))
        trades = int(row.get("trades") or 0)
        stale = row.get("missing_position_bars")
        if sharpe is None or trades < MIN_TRADES or stale is None or int(stale) != 0:
            continue
        setup = setup_of_grid_id(config_id)
        key = (sharpe, trades, -order[config_id])
        if setup not in best_key or key > best_key[setup]:
            best_key[setup] = key
            winners[setup] = {
                "config_id": config_id, "setup": setup, "trades": trades, "sharpe": str(sharpe),
                "expectancy": _jsonable(row.get("expectancy")), "backtest_run_id": row.get("backtest_run_id"),
            }
    return winners


def _iso_pair(window: tuple[date, date]) -> list[str]:
    return [window[0].isoformat(), window[1].isoformat()]


def build_tuning_summary(
    rows: Sequence[Mapping[str, Any]], *, bindings: Mapping[str, str], in_sample: tuple[date, date],
    out_of_sample: tuple[date, date], price_floor_basis: str | None = None,
) -> dict:
    """Deterministic summary of one in-sample sweep. All ten results are always listed, in grid order."""
    by_id = {row["config_id"]: row for row in rows}
    if len(rows) != len(GRID_IDS) or set(by_id) != set(GRID_IDS):
        raise Step7Error(
            "TUNING_INCOMPLETE",
            f"a tuning summary needs exactly the ten grid configurations; got {sorted(by_id)}",
        )
    ordered = []
    for config_id in GRID_IDS:
        row = _jsonable(dict(by_id[config_id]))
        row["setup"] = setup_of_grid_id(config_id)
        row["meets_min_trades"] = int(row.get("trades") or 0) >= MIN_TRADES
        ordered.append(row)
    winners = select_winners(ordered)
    return {
        "schema": TUNING_SCHEMA,
        **({} if price_floor_basis is None else {"price_floor_basis": price_floor_basis}),
        "strategy_id": STRATEGY_KEY,
        "split": "in_sample",
        "windows": {"in_sample": _iso_pair(in_sample), "out_of_sample": _iso_pair(out_of_sample)},
        "bindings": {key: bindings[key] for key in BINDING_KEYS},
        "min_trades": MIN_TRADES,
        "runs": ordered,
        "winners": winners,
        "result": "winner" if any(winners.values()) else "no winner",
        "note": (
            "In-sample only. A setup's winner is its best in-sample Sharpe among configurations with at least "
            f"{MIN_TRADES} trades; it is a freeze candidate, not an acceptance decision. Commit the frozen file "
            "before the single out-of-sample run. Not financial advice."
        ),
    }


def frozen_template(summary: Mapping[str, Any]) -> dict | None:
    """A frozen-parameters document pre-filled from the winners, or None when there is no winner."""
    winners = {setup: w for setup, w in summary["winners"].items() if w}
    if not winners:
        return None
    return {
        "schema": FROZEN_SCHEMA,
        "strategy_id": STRATEGY_KEY,
        "in_sample": list(summary["windows"]["in_sample"]),
        "out_of_sample": list(summary["windows"]["out_of_sample"]),
        **dict(summary["bindings"]),
        "setups": {
            setup: {
                "config_id": w["config_id"], "in_sample_run_id": w["backtest_run_id"],
                "in_sample_trades": w["trades"], "in_sample_sharpe": w["sharpe"],
            }
            for setup, w in sorted(winners.items())
        },
    }


def _md(value: Any) -> str:
    return "n/a" if value is None else str(value)


def tuning_markdown(summary: Mapping[str, Any]) -> str:
    windows = summary["windows"]
    lines = [
        "# volatile_swing in-sample tuning",
        "",
        "In-sample only. Not an acceptance decision and not financial advice.",
        "",
        f"- In-sample window: {windows['in_sample'][0]} to {windows['in_sample'][1]}",
        f"- Out-of-sample window to be frozen: {windows['out_of_sample'][0]} to {windows['out_of_sample'][1]}",
        *(f"- {key}: `{value}`" for key, value in summary["bindings"].items()),
        *([f"- Price floor basis: {summary['price_floor_basis']}"] if "price_floor_basis" in summary else []),
        f"- Result: {summary['result']}",
        "",
        f"| Configuration | Setup | Trades | >= {summary['min_trades']} trades | Sharpe | Expectancy | Max DD | Total return | Run ID |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for r in summary["runs"]:
        lines.append(
            f"| `{r['config_id']}` | {r['setup']} | {r['trades']} | {'yes' if r['meets_min_trades'] else 'no'} "
            f"| {_md(r.get('sharpe'))} | {_md(r.get('expectancy'))} | {_md(r.get('max_drawdown'))} "
            f"| {_md(r.get('total_return'))} | `{r.get('backtest_run_id')}` |"
        )
    lines += ["", "## Winners (best in-sample Sharpe with enough trades)", ""]
    for setup in ("A", "B"):
        winner = summary["winners"].get(setup)
        if winner:
            lines.append(f"- Setup {setup}: `{winner['config_id']}` (Sharpe {winner['sharpe']}, {winner['trades']} trades)")
        else:
            lines.append(f"- Setup {setup}: no winner (no configuration reached {summary['min_trades']} trades with a Sharpe)")
    if summary["result"] == "no winner":
        lines += ["", "No freeze template was produced: there is no winner, so nothing can be frozen."]
    return "\n".join(lines) + "\n"


def write_tuning_outputs(summary: Mapping[str, Any], report_dir: Path | str) -> dict[str, str | None]:
    """Write the summary JSON and Markdown, and the freeze template only when there is a winner.

    A template left in a reused directory by an earlier sweep is deleted before anything is written, so a
    sweep with no winner can never leave obsolete parameters behind for the runbook's copy step."""
    directory = Path(report_dir)
    summary_json = directory / SUMMARY_JSON_NAME
    summary_md = directory / SUMMARY_MARKDOWN_NAME
    (directory / TEMPLATE_NAME).unlink(missing_ok=True)
    write_json(summary_json, summary)
    summary_md.write_text(tuning_markdown(summary), encoding="utf-8")
    template = frozen_template(summary)
    template_path: Path | None = None
    if template is not None:
        template_path = directory / TEMPLATE_NAME
        write_json(template_path, template)
    return {
        "summary_json": str(summary_json), "summary_markdown": str(summary_md),
        "frozen_template": str(template_path) if template_path else None,
    }


# -- identity of everything that is not a grid parameter ------------------------------------------------------


def _universe_options(options: Mapping[str, Any] | None) -> dict[str, Any]:
    merged = {**DEFAULT_UNIVERSE_OPTIONS, **dict(options or {})}
    unknown = sorted(set(merged) - set(DEFAULT_UNIVERSE_OPTIONS))
    if unknown:
        raise Step7Error("INVALID_ARGUMENT", f"unknown universe option(s) {unknown}")
    return merged


def strategy_config_sha256(
    config: VolatileSwingConfig, *, initial_cash: Decimal, universe_options: Mapping[str, Any] | None = None,
    screening_profile_hash: str = "",
) -> str:
    """SHA-256 of everything that defines a result except the grid parameters: every other field of the loaded
    `VolatileSwingConfig` (costs, sizing, stops, holding days), the run's equity, the universe screen options and
    the screening profile. The in-sample sweep and the out-of-sample run must agree on it."""
    fields: dict[str, Any] = {}
    for f in dataclasses.fields(config):
        if f.name not in GRID_FIELDS:
            fields[f.name] = getattr(config, f.name)
    return hash_config({
        "config": fields, "initial_cash": Decimal(str(initial_cash)),
        "universe_options": _universe_options(universe_options), "screening_profile_hash": screening_profile_hash,
    })


def _symbols_sha256(names: Sequence[str]) -> str:
    return hash_config({"symbols": sorted(names)})


# -- data access -----------------------------------------------------------------------------------------------


class _WindowedProvider:
    """Serves bars only up to `limit`: a request is clamped to it and any later bar is dropped."""

    def __init__(self, inner: Any, limit: date) -> None:
        self._inner = inner
        self._limit = limit

    def bars(self, *, symbol: str, start: date, end: date, as_of: datetime) -> tuple[HistoricalBar, ...]:
        if start > self._limit:
            return ()
        found = self._inner.bars(symbol=symbol, start=start, end=min(end, self._limit), as_of=as_of)
        return tuple(bar for bar in found if bar.session_date <= self._limit)


def candidate_symbols(asset_meta: Mapping[str, Any]) -> tuple[str, ...]:
    """Sorted symbols of the operator's asset export that pass the common-stock rules, active or delisted."""
    return tuple(symbol for symbol in sorted(asset_meta) if not asset_exclusions(asset_meta[symbol]))


def delisted_symbols(asset_meta: Mapping[str, Any]) -> tuple[str, ...]:
    """The candidates the export marks inactive: they may stop before the last session or have no bars at all."""
    return tuple(symbol for symbol in candidate_symbols(asset_meta) if asset_meta[symbol].status == "inactive")


def early_end_exempt_symbols(asset_meta: Mapping[str, Any]) -> tuple[str, ...]:
    """Every candidate, active or delisted: each may stop before the last session or have no bars.

    An "active" listing can stop trading long before the export (a stale SPAC or a halted name), which
    in a backtest is the same as a delisting. The benchmark is never a candidate, so it alone must still
    reach the last closed session."""
    return candidate_symbols(asset_meta)


def _check_in_sample(window: tuple[date, date]) -> None:
    start, end = window
    if not start < end:
        raise Step7Error("IN_SAMPLE_WINDOW_INVALID", "the in-sample start must be before its end")
    if end > IN_SAMPLE_END:
        raise Step7Error(
            "IN_SAMPLE_WINDOW_INVALID",
            f"the in-sample window must end on or before {IN_SAMPLE_END}; tuning never reads out-of-sample bars",
        )


def _load_snapshot(
    *, data_source: str, snapshot_path: Path | str | None, symbols: Sequence[str] | None, benchmark: str,
    start: date, end: date, env: Mapping[str, str] | None, now: datetime, delisted: Collection[str] = (),
    raw_snapshot_path: Path | str | None = None,
):
    """Read the local snapshot and its unadjusted companion. Sweep and out-of-sample runs never fetch: an alpaca
    snapshot pair must already exist (the operator's `fetch` step creates both). `delisted` (the export's
    inactive symbols) are exempt from the last-session check, as in the fetch. Returns (split-adjusted snapshot,
    unadjusted snapshot for the universe screen's price rules, universe symbol names)."""
    path = Path(snapshot_path) if snapshot_path is not None else None
    price_path = Path(raw_snapshot_path) if raw_snapshot_path is not None else price_basis_snapshot_path(path)
    if (data_source == "alpaca" or symbols is None) and (path is None or not path.exists()):
        raise Step7Error("SNAPSHOT_MISSING", "the snapshot file does not exist; run the fetch step first")
    if data_source == "alpaca" and (price_path is None or not price_path.exists()):
        raise Step7Error(
            "SNAPSHOT_MISSING", f"the unadjusted snapshot {price_path} does not exist; run the fetch step first",
        )
    if symbols is None:
        assert path is not None
        names = tuple(sorted(s for s in read_snapshot(path).symbols if s != benchmark))
    else:
        names = tuple(sorted({s.strip().upper() for s in symbols if s.strip()} - {benchmark}))
    if not names:
        raise Step7Error("INVALID_ARGUMENT", "no universe symbols")
    common: dict[str, Any] = dict(
        data_source=data_source, symbols=tuple(sorted({*names, benchmark})), start=start, end=end, env=env,
        now=now, delisted=delisted,
    )
    snapshot = acquire_snapshot(snapshot_path=path, adjustment="split", **common)
    price_snapshot = acquire_snapshot(snapshot_path=price_path, adjustment=PRICE_BASIS_ADJUSTMENT, **common)
    return snapshot, price_snapshot, names


load_snapshot_pair = _load_snapshot  # shared with the v2 sweep and holdout
WindowedProvider = _WindowedProvider


def _bindings(
    *, base: VolatileSwingConfig, snapshot, price_snapshot, names: Sequence[str], asset_meta_path: Path | str,
    earnings_csv_path: Path | str, initial_cash: Decimal, universe_options: Mapping[str, Any] | None,
    screening_config_path: Path | str | None,
) -> dict[str, str]:
    return {
        "snapshot_hash": snapshot.content_hash,
        "price_snapshot_hash": price_snapshot.content_hash,
        "assets_csv_sha256": file_sha256(Path(asset_meta_path)),
        "earnings_csv_sha256": file_sha256(Path(earnings_csv_path)),
        "strategy_config_sha256": strategy_config_sha256(
            base, initial_cash=initial_cash, universe_options=universe_options,
            screening_profile_hash=profile_hash(load_screening_config(screening_config_path)),
        ),
        "symbols_sha256": _symbols_sha256(names),
    }


# -- in-sample sweep -------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SweepResult:
    rows: tuple[dict[str, Any], ...]
    bindings: dict[str, str]
    snapshot_end: date
    price_floor_basis: str


def run_in_sample_sweep(
    *, strategy_config_path: Path | str | None, in_sample: tuple[date, date], initial_cash: Decimal,
    data_source: str, snapshot_path: Path | str | None, asset_meta_path: Path | str,
    earnings_csv_path: Path | str, symbols: Sequence[str] | None = None, benchmark: str = BENCHMARK,
    universe_options: Mapping[str, Any] | None = None, screening_config_path: Path | str | None = None,
    freeze_date: date | None = None, env: Mapping[str, str] | None = None, now: datetime | None = None, conn=None,
    raw_snapshot_path: Path | str | None = None,
) -> SweepResult:
    """Run the ten pre-registered configurations over the in-sample window only.

    The data provider is clamped to the in-sample end: the snapshot may hold later bars (it normally runs to the
    freeze date) but none of them is requested or returned. A backtest whatever
    `strategy_controls.volatile_swing.mode` says: it reads only the scanner settings."""
    base = load_volatile_swing_config(strategy_config_path)
    if not base.enabled:
        raise BacktestError("strategy 'volatile_swing' is disabled in the strategy configuration")
    _check_in_sample(in_sample)
    in_start, in_end = in_sample
    benchmark = benchmark.strip().upper()
    options = _universe_options(universe_options)
    asset_meta = load_asset_meta(asset_meta_path)
    snapshot, price_snapshot, names = _load_snapshot(
        data_source=data_source, snapshot_path=snapshot_path, symbols=symbols, benchmark=benchmark,
        start=in_start, end=in_end, env=env, now=now or datetime.now(timezone.utc),
        delisted=early_end_exempt_symbols(asset_meta), raw_snapshot_path=raw_snapshot_path,
    )
    for loaded in (snapshot, price_snapshot):
        if freeze_date is not None and loaded.end < freeze_date:
            raise Step7Error(
                "SNAPSHOT_COVERAGE",
                f"the {loaded.adjustment} snapshot ends {loaded.end}, before the freeze date {freeze_date}",
            )
    provider = _WindowedProvider(AlpacaHistoricalDataProvider(snapshot), in_end)
    price_provider = _WindowedProvider(AlpacaHistoricalDataProvider(price_snapshot), in_end)
    end_of_data = datetime.combine(in_end, time(23, 59, 59), tzinfo=timezone.utc)
    bars: dict[str, tuple[HistoricalBar, ...]] = {}
    price_bars: dict[str, tuple[HistoricalBar, ...]] = {}
    for symbol in sorted({*names, benchmark}):
        found = provider.bars(symbol=symbol, start=snapshot.fetch_start, end=in_end, as_of=end_of_data)
        if found:
            bars[symbol] = found
        found = price_provider.bars(symbol=symbol, start=price_snapshot.fetch_start, end=in_end, as_of=end_of_data)
        if found and symbol != benchmark:
            price_bars[symbol] = found
    if benchmark not in bars:
        raise BacktestError(f"no bars for benchmark {benchmark}")
    earnings, covered = load_earnings_dates(earnings_csv_path)
    stock_bars = {s: b for s, b in bars.items() if s != benchmark}
    universe = screen_universe(
        _trading_sessions(in_start, in_end), stock_bars, asset_meta, price_bars_by_symbol=price_bars, **options,
    )
    screening_config = load_screening_config(screening_config_path)
    rows: list[dict[str, Any]] = []
    for config_id in GRID_IDS:
        result, _, _ = run_configuration(
            grid_configuration(base, config_id), config_id, in_start, in_end, universe=universe,
            earnings=earnings, covered=covered, provider=provider, bars=bars, benchmark=benchmark,
            screening_config=screening_config, snapshot_hash=snapshot.content_hash, initial_cash=initial_cash,
            conn=conn,
        )
        row = summarize_backtest(result.backtest_result, result.metrics)
        row.pop("exit_reasons", None)
        rows.append({"config_id": config_id, "setup": setup_of_grid_id(config_id), **row})
    bindings = _bindings(
        base=base, snapshot=snapshot, price_snapshot=price_snapshot, names=names, asset_meta_path=asset_meta_path,
        earnings_csv_path=earnings_csv_path, initial_cash=initial_cash, universe_options=options,
        screening_config_path=screening_config_path,
    )
    return SweepResult(
        rows=tuple(rows), bindings=bindings, snapshot_end=snapshot.end,
        price_floor_basis=price_floor_basis(price_snapshot.adjustment),
    )


# -- frozen parameters ------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class FrozenSetup:
    config_id: str


@dataclass(frozen=True)
class FrozenParameters:
    path: Path
    sha256: str
    commit: str
    snapshot_hash: str
    price_snapshot_hash: str
    assets_csv_sha256: str
    earnings_csv_sha256: str
    strategy_config_sha256: str
    symbols_sha256: str
    in_sample: tuple[date, date]
    out_of_sample: tuple[date, date]
    setups: Mapping[str, FrozenSetup]


def _is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def _window(path: Path, doc: Mapping[str, Any], key: str) -> tuple[date, date]:
    raw = doc.get(key)
    try:
        if not isinstance(raw, list) or len(raw) != 2:
            raise ValueError
        return date.fromisoformat(raw[0]), date.fromisoformat(raw[1])
    except (ValueError, TypeError):
        raise Step7Error("FROZEN_PARAMETERS_INVALID", f"{path}: {key} must be [start, end] ISO dates") from None


def load_frozen_parameters(path: Path | str, *, require_committed: bool = True) -> FrozenParameters:
    """Read and validate a frozen-parameters file. With `require_committed` (the default, and the only mode the
    out-of-sample run uses) the file must be tracked by git and have no staged or unstaged change."""
    path = Path(path)
    try:
        raw = path.read_bytes()
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise Step7Error(
            "FROZEN_PARAMETERS_INVALID", f"cannot read frozen parameters {path}: {type(exc).__name__}"
        ) from None
    if not isinstance(doc, dict) or doc.get("schema") != FROZEN_SCHEMA or doc.get("strategy_id") != STRATEGY_KEY:
        raise Step7Error("FROZEN_PARAMETERS_INVALID", f"{path} is not a {FROZEN_SCHEMA} document for {STRATEGY_KEY}")
    for key in BINDING_KEYS:
        if not _is_sha256(doc.get(key)):
            raise Step7Error("FROZEN_PARAMETERS_INVALID", f"{path}: {key} must be a lowercase SHA-256")
    in_sample = _window(path, doc, "in_sample")
    out_of_sample = _window(path, doc, "out_of_sample")
    if not in_sample[0] < in_sample[1] <= IN_SAMPLE_END:
        raise Step7Error("FROZEN_PARAMETERS_INVALID", f"{path}: in_sample must end on or before {IN_SAMPLE_END}")
    if out_of_sample[0] < OOS_START or out_of_sample[0] <= in_sample[1] or out_of_sample[1] < out_of_sample[0]:
        raise Step7Error(
            "FROZEN_PARAMETERS_INVALID",
            f"{path}: out_of_sample must start on or after {OOS_START}, after the in-sample end, and not end before it starts",
        )
    raw_setups = doc.get("setups")
    if not isinstance(raw_setups, dict) or not raw_setups:
        raise Step7Error("FROZEN_PARAMETERS_INVALID", f"{path}: setups must name at least one setup")
    setups: dict[str, FrozenSetup] = {}
    for setup, spec in raw_setups.items():
        config_id = spec.get("config_id") if isinstance(spec, dict) else None
        if setup not in ("A", "B") or config_id not in GRID_IDS or setup_of_grid_id(config_id) != setup:
            raise Step7Error(
                "FROZEN_PARAMETERS_INVALID",
                f"{path}: setup {setup!r} needs a grid config_id of its own setup (one of {GRID_IDS})",
            )
        setups[setup] = FrozenSetup(config_id)
    commit = committed_revision(path) if require_committed else "uncommitted"
    return FrozenParameters(
        path=path, sha256=hashlib.sha256(raw).hexdigest(), commit=commit,
        snapshot_hash=doc["snapshot_hash"], price_snapshot_hash=doc["price_snapshot_hash"],
        assets_csv_sha256=doc["assets_csv_sha256"],
        earnings_csv_sha256=doc["earnings_csv_sha256"], strategy_config_sha256=doc["strategy_config_sha256"],
        symbols_sha256=doc["symbols_sha256"], in_sample=in_sample, out_of_sample=out_of_sample, setups=setups,
    )


# -- run-once ledger ---------------------------------------------------------------------------------------------


def _ledger_schema(strategy_key: str) -> str:
    try:
        return LEDGER_SCHEMAS[strategy_key]
    except KeyError:
        raise Step7Error("INVALID_ARGUMENT", f"no run-once ledger for strategy {strategy_key!r}") from None


def reserve_oos_run(
    frozen_path: Path, setup: str, entry: Mapping[str, Any], *, strategy_key: str = STRATEGY_KEY,
) -> None:
    """Claim a setup's single out-of-sample run. Refused for a committed setup (identical run or not) and for a
    pending one with a different run ID; only the identical interrupted run may complete."""
    reserve_run(frozen_path, setup, entry, schema=_ledger_schema(strategy_key), refuse_committed=True)


def commit_oos_run(
    frozen_path: Path, setup: str, entry: Mapping[str, Any], *, strategy_key: str = STRATEGY_KEY,
) -> None:
    commit_run(frozen_path, setup, entry, schema=_ledger_schema(strategy_key))


def reserve_oos_runs(
    frozen_path: Path, entries: Mapping[str, Mapping[str, Any]], *, strategy_key: str = STRATEGY_KEY,
) -> tuple[str, ...]:
    """Claim every setup's single out-of-sample run in one locked step and return the setups still to commit.

    A setup with no entry is reserved. A pending entry with the identical run ID is an interrupted run and may
    complete. A committed entry with the identical run ID is accepted only while another setup of the same run
    is still pending or new: that is the same experiment interrupted between its per-setup commits, and it
    stays committed (it is not committed again). Everything else is refused: a different run ID for any setup,
    or every setup already committed (the run happened; the gate allows one). Nothing is written on refusal."""
    if not entries:
        raise Step7Error("OOS_LEDGER_INVALID", "an out-of-sample run needs at least one setup")
    for setup, entry in entries.items():
        run_id = entry.get("run_id")
        if not isinstance(run_id, str) or not run_id:
            raise Step7Error("OOS_LEDGER_INVALID", f"the out-of-sample reservation for {setup} needs a run_id")
    schema = _ledger_schema(strategy_key)
    with ledger_lock(frozen_path):
        doc = read_ledger(frozen_path, schema=schema)
        runs = doc["runs"]
        to_commit: list[str] = []
        for setup, entry in entries.items():
            prior = runs.get(setup)
            if prior is None:
                to_commit.append(setup)
                continue
            if prior.get("run_id") != entry["run_id"]:
                raise _refuse_different(setup, prior)
            if prior.get("status", STATUS_COMMITTED) == STATUS_PENDING:
                to_commit.append(setup)
        if not to_commit:
            setup = next(iter(entries))
            raise _refuse_different(setup, runs[setup])
        changed = False
        for setup in to_commit:
            if setup not in runs:
                runs[setup] = {**dict(entries[setup]), "status": STATUS_PENDING}
                changed = True
        if changed:
            write_json(ledger_path(frozen_path), doc)
    return tuple(to_commit)


# -- the single out-of-sample run ----------------------------------------------------------------------------------


def _require_match(label: str, actual: str, frozen_value: str, hint: str) -> None:
    if actual != frozen_value:
        raise Step7Error("FROZEN_PARAMETERS_MISMATCH", f"the {label} differs from the frozen one; {hint}")


def run_out_of_sample(
    *, frozen_path: Path | str, report_dir: Path | str, strategy_config_path: Path | str | None,
    initial_cash: Decimal, data_source: str, snapshot_path: Path | str | None, asset_meta_path: Path | str,
    earnings_csv_path: Path | str, symbols: Sequence[str] | None = None, benchmark: str = BENCHMARK,
    universe_options: Mapping[str, Any] | None = None, screening_config_path: Path | str | None = None,
    random_runs: int = DEFAULT_RANDOM_RUNS, random_seed: int = DEFAULT_RANDOM_SEED,
    env: Mapping[str, str] | None = None, now: datetime | None = None, conn=None,
    raw_snapshot_path: Path | str | None = None,
) -> dict[str, Any]:
    """The single out-of-sample run. Parameters and both windows come only from the committed frozen file; every
    input is checked against the frozen bindings before the ledger is touched, and every setup is reserved before
    any report is published."""
    frozen = load_frozen_parameters(Path(frozen_path))  # refuses an uncommitted or modified file
    base = load_volatile_swing_config(strategy_config_path)
    if not base.enabled:
        raise BacktestError("strategy 'volatile_swing' is disabled in the strategy configuration")
    benchmark = benchmark.strip().upper()
    options = _universe_options(universe_options)
    oos_start, oos_end = frozen.out_of_sample
    snapshot, price_snapshot, names = _load_snapshot(
        data_source=data_source, snapshot_path=snapshot_path, symbols=symbols, benchmark=benchmark,
        start=frozen.in_sample[0], end=oos_end, env=env, now=now or datetime.now(timezone.utc),
        delisted=early_end_exempt_symbols(load_asset_meta(asset_meta_path)), raw_snapshot_path=raw_snapshot_path,
    )
    bindings = _bindings(
        base=base, snapshot=snapshot, price_snapshot=price_snapshot, names=names, asset_meta_path=asset_meta_path,
        earnings_csv_path=earnings_csv_path, initial_cash=initial_cash, universe_options=options,
        screening_config_path=screening_config_path,
    )
    _require_match("snapshot", bindings["snapshot_hash"], frozen.snapshot_hash, "refetching would change the data")
    _require_match("unadjusted price snapshot", bindings["price_snapshot_hash"], frozen.price_snapshot_hash,
                   "the universe screen's price rules would read different data")
    _require_match("asset export (assets CSV SHA-256)", bindings["assets_csv_sha256"], frozen.assets_csv_sha256,
                   "the universe would change")
    _require_match("earnings CSV SHA-256", bindings["earnings_csv_sha256"], frozen.earnings_csv_sha256,
                   "the earnings guard would change")
    _require_match("strategy configuration (non-grid settings, equity, universe options, screening profile)",
                   bindings["strategy_config_sha256"], frozen.strategy_config_sha256,
                   "it is not the one the grid was tuned under")
    _require_match("symbol set", bindings["symbols_sha256"], frozen.symbols_sha256, "the universe would change")

    config_ids = tuple(frozen.setups[setup].config_id for setup in sorted(frozen.setups))
    entries: dict[str, dict[str, Any]] = {}
    for setup in sorted(frozen.setups):
        config_id = frozen.setups[setup].config_id
        run_id = hash_config({
            "setup": setup, "config_id": config_id, "frozen_parameters_sha256": frozen.sha256,
            "frozen_parameters_commit": frozen.commit, "in_sample": _iso_pair(frozen.in_sample),
            "out_of_sample": _iso_pair(frozen.out_of_sample), "random_runs": random_runs,
            "random_seed": random_seed, **bindings,
        })
        entries[setup] = {
            "run_id": run_id, "config_id": config_id, "frozen_parameters_sha256": frozen.sha256,
            "frozen_parameters_commit": frozen.commit, "strategy_config_sha256": frozen.strategy_config_sha256,
        }
    # Reserve every setup in one locked step before running or publishing anything; any refusal stops the run.
    # An identical run interrupted between its per-setup commits completes only the setups still pending.
    to_commit = reserve_oos_runs(frozen.path, entries)

    report = run_volatile_swing_report(
        strategy_config_path=strategy_config_path, symbols=names, in_sample=frozen.in_sample,
        out_of_sample=(oos_start, oos_end), initial_cash=initial_cash, data_source=data_source,
        snapshot_path=snapshot_path, asset_meta_path=asset_meta_path, earnings_csv_path=earnings_csv_path,
        frozen_config_ids=config_ids, benchmark=benchmark, random_runs=random_runs, random_seed=random_seed,
        universe_options=options, screening_config_path=screening_config_path, env=env, now=now, conn=conn,
        raw_snapshot_path=raw_snapshot_path,
    )
    directory = Path(report_dir)
    directory.mkdir(parents=True, exist_ok=True)
    json_text = render_json(report)
    json_path = directory / OOS_REPORT_JSON_NAME
    md_path = directory / OOS_REPORT_MARKDOWN_NAME
    json_path.write_text(json_text, encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    report_sha = hashlib.sha256(json_text.encode("utf-8")).hexdigest()
    summary: dict[str, Any] = {}
    for setup, entry in entries.items():
        verdict = report["gate"][setup]["verdict"]
        if setup in to_commit:
            commit_oos_run(frozen.path, setup, {**entry, "verdict": verdict, "report_sha256": report_sha})
        summary[setup] = {
            "run_id": entry["run_id"], "config_id": entry["config_id"], "verdict": verdict,
            "trades": report["setups"][setup]["trades"],
        }
    return {
        "mode": "backtest", "setups": summary, "frozen_parameters_commit": frozen.commit,
        "report_json": str(json_path), "report_markdown": str(md_path), "report_sha256": report_sha,
        "note": "Research output only; not financial advice. Fill plan section 5.1 by hand and commit the ledger.",
    }


# -- command line (operator-run) --------------------------------------------------------------------------------------


def _err(code: str, message: str) -> int:
    print(json.dumps({"error": {"code": code, "message": message}}, indent=2, sort_keys=True))
    return 2


def _parse(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="volatile_swing_step7",
        description="volatile_swing Step 5 tooling. Operator-run; research only, not financial advice.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def universe(p: argparse.ArgumentParser) -> None:
        p.add_argument("--min-price", type=Decimal)
        p.add_argument("--min-dollar-volume", type=Decimal)
        p.add_argument("--min-history", type=int)
        p.add_argument("--top-fraction", type=Decimal)

    def inputs(p: argparse.ArgumentParser) -> None:
        p.add_argument("--snapshot", required=True)
        p.add_argument("--assets-csv", required=True)
        p.add_argument("--earnings-csv", required=True)
        p.add_argument("--strategy-config")
        p.add_argument("--initial-cash", type=Decimal, default=Decimal("100000"))
        p.add_argument("--data-source", choices=("alpaca", "fixture"), default="alpaca")
        p.add_argument("--raw-snapshot", help="unadjusted snapshot (default: <snapshot stem>.raw<suffix>)")
        p.add_argument("--screening-config", help="screening profile (default: config/screening.yaml)")
        universe(p)

    fetch = sub.add_parser("fetch", help="OPERATOR ONLY, credentialed: fetch the Alpaca daily-bar snapshot")
    fetch.add_argument("--assets-csv", required=True)
    fetch.add_argument("--snapshot", required=True)
    fetch.add_argument(
        "--raw-snapshot", help="where the adjustment=raw snapshot goes (default: <snapshot stem>.raw<suffix>)",
    )
    fetch.add_argument("--start", type=date.fromisoformat, default=IN_SAMPLE_START)
    fetch.add_argument("--freeze-date", type=date.fromisoformat, required=True)
    fetch.add_argument("--benchmark", default=BENCHMARK)
    # IEX history starts 2020-07-27 and IEX volume is a small slice of the consolidated tape, which
    # would shrink the in-sample window and distort the dollar-volume screen; SIP is the default.
    fetch.add_argument("--feed", choices=("sip", "iex"), default="sip")

    sweep = sub.add_parser("sweep", help="OPERATOR ONLY: in-sample sweep of the ten grid configurations")
    inputs(sweep)
    sweep.add_argument("--in-sample-start", type=date.fromisoformat, default=IN_SAMPLE_START)
    sweep.add_argument("--in-sample-end", type=date.fromisoformat, default=IN_SAMPLE_END)
    sweep.add_argument("--freeze-date", type=date.fromisoformat, required=True)
    sweep.add_argument("--report-dir", default="reports/volatile-swing")

    check = sub.add_parser("check-freeze", help="verify the frozen file is committed and unmodified")
    check.add_argument("--frozen-params", required=True)

    oos = sub.add_parser("oos", help="OPERATOR ONLY: the single out-of-sample run")
    inputs(oos)
    oos.add_argument("--frozen-params", required=True)
    oos.add_argument("--report-dir", default="reports/volatile-swing")
    oos.add_argument("--random-runs", type=int, default=DEFAULT_RANDOM_RUNS)
    oos.add_argument("--random-seed", type=int, default=DEFAULT_RANDOM_SEED)
    return parser.parse_args(argv)


def _universe_from(args: argparse.Namespace) -> dict[str, Any]:
    names = {"min_price": args.min_price, "min_dollar_volume": args.min_dollar_volume,
             "min_history": args.min_history, "top_fraction": args.top_fraction}
    return {key: value for key, value in names.items() if value is not None}


def main(argv: Sequence[str] | None = None, *, env: Mapping[str, str] | None = None) -> int:
    args = _parse(argv)
    try:
        if args.command == "check-freeze":
            frozen = load_frozen_parameters(Path(args.frozen_params))
            print(json.dumps({
                "committed": True, "commit": frozen.commit, "sha256": frozen.sha256,
                "setups": {s: v.config_id for s, v in sorted(frozen.setups.items())},
                "windows": {"in_sample": _iso_pair(frozen.in_sample), "out_of_sample": _iso_pair(frozen.out_of_sample)},
            }, indent=2, sort_keys=True))
            return 0
        if args.command == "fetch":
            snapshot_path = Path(args.snapshot)
            price_path = (Path(args.raw_snapshot) if args.raw_snapshot
                          else price_basis_snapshot_path(snapshot_path))
            assert price_path is not None
            if price_path.resolve() == snapshot_path.resolve():
                return _err("INVALID_ARGUMENT", "--raw-snapshot must differ from --snapshot")
            for target in (snapshot_path, price_path):
                if target.exists():
                    return _err("SNAPSHOT_EXISTS", f"{target} already exists; fetch never overwrites a snapshot")
            if args.freeze_date < OOS_START:
                return _err("INVALID_ARGUMENT", f"--freeze-date must be on or after {OOS_START}")
            benchmark = args.benchmark.strip().upper()
            asset_meta = load_asset_meta(args.assets_csv)
            names = candidate_symbols(asset_meta)
            fetch_args: dict[str, Any] = dict(
                data_source="alpaca", symbols=tuple(sorted({*names, benchmark})), start=args.start,
                end=args.freeze_date, env=env, now=datetime.now(timezone.utc),
                delisted=early_end_exempt_symbols(asset_meta), feed=args.feed,
            )
            # The split-adjusted bars drive signals and returns; the unadjusted companion is what the universe
            # screen's price and dollar-volume rules read (no later split may rescale an earlier session).
            snapshot = acquire_snapshot(snapshot_path=snapshot_path, adjustment="split", **fetch_args)
            price_snapshot = acquire_snapshot(
                snapshot_path=price_path, adjustment=PRICE_BASIS_ADJUSTMENT, **fetch_args,
            )
            print(json.dumps({
                "snapshot": str(snapshot_path), "snapshot_hash": snapshot.content_hash, "feed": args.feed,
                "symbols": len(snapshot.symbols), "fetch_start": snapshot.fetch_start.isoformat(),
                "end": snapshot.end.isoformat(), "price_snapshot": str(price_path),
                "price_snapshot_hash": price_snapshot.content_hash,
            }, indent=2, sort_keys=True))
            return 0
        common: dict[str, Any] = dict(
            strategy_config_path=args.strategy_config, initial_cash=args.initial_cash,
            data_source=args.data_source, snapshot_path=args.snapshot, asset_meta_path=args.assets_csv,
            earnings_csv_path=args.earnings_csv, universe_options=_universe_from(args), env=env,
            raw_snapshot_path=args.raw_snapshot, screening_config_path=args.screening_config,
        )
        if args.command == "sweep":
            if args.freeze_date < OOS_START:
                return _err("INVALID_ARGUMENT", f"--freeze-date must be on or after {OOS_START}")
            in_sample = (args.in_sample_start, args.in_sample_end)
            result = run_in_sample_sweep(in_sample=in_sample, freeze_date=args.freeze_date, **common)
            summary = build_tuning_summary(
                result.rows, bindings=result.bindings, in_sample=in_sample,
                out_of_sample=(OOS_START, args.freeze_date), price_floor_basis=result.price_floor_basis,
            )
            outputs = write_tuning_outputs(summary, args.report_dir)
            print(json.dumps({**summary, "outputs": outputs}, indent=2, sort_keys=True))
            return 0
        outcome = run_out_of_sample(
            frozen_path=args.frozen_params, report_dir=args.report_dir, random_runs=args.random_runs,
            random_seed=args.random_seed, **common,
        )
        print(json.dumps(outcome, indent=2, sort_keys=True))
        return 0
    except Step7Error as exc:
        return _err(exc.code, str(exc))
    except BacktestError as exc:
        return _err("BACKTEST_ERROR", str(exc))
    except StrategyConfigError as exc:
        return _err("STRATEGY_CONFIG_ERROR", str(exc))
    except EarningsSurpriseError as exc:
        return _err("EARNINGS_CSV_ERROR", str(exc))


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())

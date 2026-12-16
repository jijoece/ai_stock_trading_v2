"""volatile_swing report builder and backtest-only runner entry (docs/volatile-swing-plan.md Step 4).

`build_report` is a pure function over already-computed pieces and returns a deterministic dict;
`render_json` / `render_markdown` turn it into the two report files. `run_volatile_swing_report` is the
runner entry: it reads only a local snapshot (or the offline fixture source), the operator's asset and
earnings CSVs and the strategy configuration, then runs each setup, the ten grid configurations
in-sample, and the baselines.

Research only. The loader refuses any `volatile_swing` mode except `backtest`; nothing here calls a
broker, a model or a scheduler, and the report never changes activation. A credentialed Alpaca fetch
happens only when the operator asks for `data_source="alpaca"` and the snapshot file is missing
(`acquire_snapshot`); tests use the fixture source.

Slot filling: the runner ranks each session's signals with `order_candidates` and passes that order to
the engine (`preserve_signal_order`), so when fewer slots are free than there are candidates, the
best-ranked candidates that actually fill take them. Signals are not pre-capped: a held symbol or an
unfilled limit leaves its slot to the next-ranked candidate.

Known limitations, stated in the report caveats:
* Random-entry baselines follow the exit conventions documented in `volatile_swing_baselines`.
* The earnings guard reads filed report dates in place of the historical scheduled calendar
  (`volatile_swing.earnings_window_covered`), so historical eligibility is not point in time.
"""
from __future__ import annotations

import json
from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..analysis.screener import load_screening_config
from ..evaluation.market_calendar import is_trading_day, next_trading_session
from ..strategies.backtest_adapter import run_strategy_backtest
from ..strategies.config import VolatileSwingConfig, load_volatile_swing_config
from ..strategies.contracts import StrategySignal
from ..strategies.earnings_dates import load_earnings_dates
from ..strategies.volatile_swing import (
    MAX_REPORT_GAP_DAYS,
    STRATEGY_ID,
    VolatileSwingStrategy,
    order_candidates,
    volatile_swing_backtest_configuration,
)
from .alpaca_history import AlpacaHistoricalDataProvider, warmup_start
from .configuration import BacktestConfiguration
from .models import BacktestError, HistoricalBar
from .screening_profile import profile_hash
from .signal_replay import ReplayResult, replay_signals
from .strategy_backtest_runner import MEAN_REVERSION_NOTE, _jsonable, acquire_snapshot, build_strategy
from .volatile_swing_baselines import (
    GATE_MAX_DRAWDOWN,
    GATE_MIN_TRADES,
    GRID_IDS,
    REPORTED_EXIT_REASONS,
    SETUPS,
    GateResult,
    daily_returns,
    equal_weight_universe_buy_and_hold,
    equity_curve,
    evaluate_gate,
    grid_configuration,
    random_entry_baseline,
    setup_of_grid_id,
    sharpe_ratio,
    spy_buy_and_hold,
    summarize_backtest,
    survivorship_coverage,
)
from .volatile_universe import asset_exclusions, load_asset_meta, screen_universe

REPORT_VERSION = 1
DEFAULT_RANDOM_RUNS = 200
DEFAULT_RANDOM_SEED = 20240101
# The universe screen's price and dollar-volume rules read what each session actually traded at
# (`volatile_universe` "Price basis"); signals and returns keep the split-adjusted snapshot.
PRICE_BASIS_ADJUSTMENT = "raw"


def price_basis_snapshot_path(snapshot_path: Path | str | None) -> Path | None:
    """The unadjusted companion of a split-adjusted snapshot: `<stem>.raw<suffix>` beside it."""
    if snapshot_path is None:
        return None
    path = Path(snapshot_path)
    return path.with_name(f"{path.stem}.{PRICE_BASIS_ADJUSTMENT}{path.suffix}")


def price_floor_basis(price_adjustment: str) -> str:
    """Which closes the universe's price floor read, from the adjustment of the snapshot it screened."""
    return "raw" if price_adjustment == PRICE_BASIS_ADJUSTMENT else "split_adjusted"


BASE_CAVEATS = (
    "Research output only; not financial advice.",
    "Sharpe is the annualised (sqrt 252) mean over sample standard deviation of consecutive-session equity "
    "returns with a zero risk-free rate, computed the same way for the strategy, SPY and every random run.",
    "Costs are the strategy's own: base slippage per side, a multiple of it on STOP and STOP_GAP exits, and "
    "any per-order fee in the engine configuration. Expectancy is mean realised P/L per closed trade after those costs.",
    "Open slots are filled in the strategy's rank order (setup A by lowest RSI(2), setup B closest to the "
    "range bottom, ties by symbol); candidates beyond the free slots are rejected by the engine's position cap.",
    "Any open position marked at a stale close (no bar for the session, e.g. a delisted name) fails the "
    "gate (no_stale_position_marks) and disqualifies a configuration from the in-sample winner selection.",
    "Random-entry baselines: setup B entries use a range exit level from their own prior 20-session range "
    "and fall back to stop/time exits when the close is already at or above it; earnings guards are not applied.",
    "Earnings guard: report dates are actual SEC filing dates standing in for the scheduled calendar a live "
    "run reads (`--upcoming-earnings-csv`). A historical window counts as covered by the first filed report "
    f"after it (at most {MAX_REPORT_GAP_DAYS} days after the previous one), a date not necessarily announced "
    "by the signal session, so eligibility and trade counts can exceed what a point-in-time calendar allows.",
    "The context baselines (mean_reversion, equal-weight universe) are reported but do not decide the gate.",
    "A single run is not evidence for changing activation_stage. The gate is evaluated by the operator.",
)


# ---- report assembly (pure) ---------------------------------------------------------------------

def _gate_dict(result: GateResult) -> dict[str, Any]:
    return {
        "setup": result.setup, "passed": result.passed, "verdict": "PASS" if result.passed else "FAIL",
        "failures": list(result.failures),
        "checks": [
            {"name": c.name, "passed": c.passed, "value": c.value, "threshold": c.threshold}
            for c in result.checks
        ],
    }


def build_report(
    *, strategy_config: VolatileSwingConfig, in_sample: tuple[date, date], out_of_sample: tuple[date, date],
    setups: Mapping[str, Mapping[str, Any]], spy: Mapping[str, Any],
    context: Mapping[str, Mapping[str, Any]], survivorship: Mapping[str, Any],
    grid: Mapping[str, Mapping[str, Any]], frozen_config_ids: Sequence[str] = (),
    data: Mapping[str, Any] | None = None, extra_caveats: Sequence[str] = (),
    diagnostics: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble the deterministic report. Each `setups[setup]` holds `summarize_backtest` fields plus
    `random_entry` (the `random_entry_baseline` dict); `grid` must hold exactly the ten grid ids.

    `diagnostics`, when given, maps a label to a `research_diagnostics.diagnostics_block` (optionally with
    `funnel` and `gate`); without it the report has no such section."""
    if set(grid) != set(GRID_IDS):
        missing, extra = sorted(set(GRID_IDS) - set(grid)), sorted(set(grid) - set(GRID_IDS))
        raise BacktestError(f"grid results must cover exactly the ten configurations (missing {missing}, extra {extra})")
    if not setups or any(setup not in SETUPS for setup in setups):
        raise BacktestError(f"setups must be a non-empty subset of {SETUPS}")
    gates: dict[str, dict[str, Any]] = {}
    per_setup: dict[str, dict[str, Any]] = {}
    for setup in sorted(setups):
        figures = dict(setups[setup])
        random_entry = figures.get("random_entry")
        if random_entry is None:
            raise BacktestError(f"setup {setup} has no random_entry baseline")
        exits = {reason: 0 for reason in REPORTED_EXIT_REASONS}
        exits.update(figures.get("exit_reasons", {}))
        figures["exit_reasons"] = dict(sorted(exits.items()))
        per_setup[setup] = figures
        gates[setup] = _gate_dict(evaluate_gate(
            setup=setup, trades=figures["trades"], expectancy=figures["expectancy"], sharpe=figures["sharpe"],
            max_drawdown=figures["max_drawdown"], spy_sharpe=spy.get("sharpe"),
            random_p95_sharpe=random_entry["sharpe"]["p95"],
            missing_position_bars=figures.get("missing_position_bars"),
        ))
    grid_rows = []
    for config_id in GRID_IDS:
        row = dict(grid[config_id])
        row["config_id"] = config_id
        row["setup"] = setup_of_grid_id(config_id)
        row["meets_min_trades"] = row.get("trades", 0) >= GATE_MIN_TRADES
        grid_rows.append(row)
    caveats = list(BASE_CAVEATS) + [survivorship["caveat"]] + list(extra_caveats)
    report = {
        "report_version": REPORT_VERSION,
        "strategy_id": STRATEGY_ID,
        "stage": "research",
        "windows": {
            "in_sample": [in_sample[0], in_sample[1]], "out_of_sample": [out_of_sample[0], out_of_sample[1]],
        },
        "strategy_config": {
            "configuration_hash": strategy_config.configuration_hash, "frozen_config_ids": sorted(frozen_config_ids),
            "slippage_bps": strategy_config.slippage_bps,
            "stop_slippage_multiplier": strategy_config.stop_slippage_multiplier,
            "max_open_positions": strategy_config.max_open_positions,
            "maximum_holding_days": strategy_config.maximum_holding_days,
        },
        "data": dict(data or {}),
        "gate_thresholds": {
            "min_trades": GATE_MIN_TRADES, "max_drawdown": GATE_MAX_DRAWDOWN,
            "note": "Evaluated by the operator on the single out-of-sample run; see docs/volatile-swing-plan.md section 6.",
        },
        "setups": per_setup,
        "gate": gates,
        "baselines": {"spy_buy_and_hold": dict(spy), "context": {k: dict(v) for k, v in sorted(context.items())}},
        "survivorship": dict(survivorship),
        "grid_in_sample": grid_rows,
        "caveats": caveats,
    }
    if diagnostics:
        section: dict[str, dict[str, Any]] = {}
        for label in sorted(diagnostics):
            block = dict(diagnostics[label])
            if isinstance(block.get("gate"), GateResult):
                block["gate"] = _gate_dict(block["gate"])
            section[label] = block
        report["diagnostics"] = section
    return report


def render_json(report: Mapping[str, Any]) -> str:
    return json.dumps(_jsonable(report), indent=2, sort_keys=True) + "\n"


def _cell(value: Any) -> str:
    value = _jsonable(value)
    return "n/a" if value is None else str(value)


def _table(header: Sequence[str], rows: Iterable[Sequence[Any]]) -> list[str]:
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    return lines + ["| " + " | ".join(_cell(value) for value in row) + " |" for row in rows]


def _interval_cell(interval: Mapping[str, Any] | None) -> str:
    return "n/a" if interval is None else f"{interval['low']} to {interval['high']}"


def _diagnostics_markdown(section: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The optional diagnostics section (already JSON-ready values). Only the parts a block holds are shown."""
    out = ["", "## Diagnostics", ""]
    out += _table(
        ("Variant", "Entry order", "Orders", "Filled", "LIMIT_NOT_FILLED", "LIMIT_NOT_FILLED rate"),
        [
            (label, block.get("entry_order"), *(block.get("limit_fill", {}).get(key) for key in (
                "orders", "filled", "limit_not_filled", "limit_not_filled_rate")))
            for label, block in sorted(section.items())
        ],
    )
    for label, block in sorted(section.items()):
        out += ["", f"### {label}"]
        if "gate" in block:
            gate = block["gate"]
            out += ["", f"Development gate: {gate['verdict']} (failed: {', '.join(gate['failures']) or 'none'})"]
        if "funnel" in block:
            years = sorted({year for row in block["funnel"] for year in row["by_year"]})
            out += ["", "#### Funnel", ""] + _table(
                ("Stage", "Total", "Active", "Delisted", *years),
                [
                    (row["stage"], row["total"], row["by_status"].get("active"), row["by_status"].get("delisted"),
                     *(None if row["total"] is None else row["by_year"].get(year, 0) for year in years))
                    for row in block["funnel"]
                ],
            )
        if "excursions" in block:
            summary = block["excursions"]
            names = ("mae_atr", "mfe_atr", "holding_sessions")
            keys = sorted(summary["mae_atr"], key=lambda key: int(key[1:]))
            out += ["", "#### Trade excursions (ATR at entry)", ""] + _table(
                ("Measure", *keys), [(name, *(summary[name][key] for key in keys)) for name in names],
            )
            out += [""] + _table(
                ("Exit reason", "Trades", "Net P/L", "Median MAE", "Median MFE"),
                [
                    (reason, row["trades"], row["net_pnl"], row["median_mae_atr"], row["median_mfe_atr"])
                    for reason, row in sorted(summary["by_exit_reason"].items())
                ],
            )
        if "exposure" in block:
            out += ["", "#### Exposure", ""] + [f"- {key}: {_cell(value)}" for key, value in sorted(
                block["exposure"].items())]
        if "per_year" in block:
            out += ["", "#### Per year", ""] + _table(
                ("Year", "Trades", "Expectancy", "Net P/L", "Sharpe"),
                [
                    (year, row["trades"], row["expectancy"], row["net_pnl"], row["sharpe"])
                    for year, row in sorted(block["per_year"].items())
                ],
            )
        if "concentration" in block:
            found = block["concentration"]
            out += ["", "#### Concentration of net profit", "",
                    f"- Net profit: {_cell(found['net_profit'])}",
                    f"- Top stock: {_cell(found['top_stock'])}, share {_cell(found['top_stock_share'])}",
                    f"- Top 5 stocks share: {_cell(found['top_5_share'])}"]
            for title, key in (("Year", "by_year"), ("Sector", "by_sector")):
                if found.get(key):
                    out += [""] + _table(
                        (title, "Net P/L", "Share"),
                        [(name, row["net_pnl"], row["share"]) for name, row in sorted(found[key].items())],
                    )
        if "bootstrap" in block or "expectancy_bootstrap" in block:
            returns = block.get("bootstrap", {})
            trades = block.get("expectancy_bootstrap", {})
            out += ["", "#### Block bootstrap (90% intervals)", "",
                    f"- Mean daily return: {_interval_cell(returns.get('mean_daily_return'))}",
                    f"- Sharpe: {_interval_cell(returns.get('sharpe'))}",
                    f"- Trade expectancy: {_interval_cell(trades.get('expectancy'))}"]
        if "drawdown_breaches" in block:
            breaches = block["drawdown_breaches"]
            out += ["", "#### Drawdown breach sessions", "", f"- Sessions: {len(breaches)}"]
            if breaches:
                out += [""] + _table(
                    ("Session", "Positions open"),
                    [(row["session"], ", ".join(row["open_symbols"]) or "none") for row in breaches],
                )
    return out


def render_markdown(report: Mapping[str, Any]) -> str:
    r = _jsonable(report)
    out: list[str] = ["# volatile_swing backtest report", "", "Research output only; not financial advice.", ""]
    windows = r["windows"]
    out += [
        f"- Strategy: `{r['strategy_id']}` ({r['stage']} stage), configuration `{r['strategy_config']['configuration_hash'] or 'n/a'}`",
        f"- In-sample: {windows['in_sample'][0]} to {windows['in_sample'][1]}",
        f"- Out-of-sample: {windows['out_of_sample'][0]} to {windows['out_of_sample'][1]}",
        f"- Frozen configurations: {', '.join(r['strategy_config']['frozen_config_ids']) or 'none (base configuration)'}",
        *([f"- Price floor basis: {r['data']['price_floor_basis']}"] if "price_floor_basis" in r["data"] else []),
        "", "## Acceptance gate (out of sample)", "",
        "| Setup | Verdict | Failed checks |", "|---|---|---|",
    ]
    for setup, gate in r["gate"].items():
        out.append(f"| {setup} | {gate['verdict']} | {', '.join(gate['failures']) or 'none'} |")
    out += ["", "## Per-setup metrics (out of sample)", "",
            "| Setup | Run ID | Trades | Expectancy | Sharpe | Max DD | Total return | Win rate | Random p50 Sharpe | Random p95 Sharpe |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for setup, s in r["setups"].items():
        rnd = s["random_entry"]
        out.append(
            f"| {setup} | {_cell(s['backtest_run_id'])} | {s['trades']} | {_cell(s['expectancy'])} | {_cell(s['sharpe'])} "
            f"| {_cell(s['max_drawdown'])} | {_cell(s['total_return'])} | {_cell(s['win_rate'])} "
            f"| {_cell(rnd['sharpe']['p50'])} | {_cell(rnd['sharpe']['p95'])} |"
        )
    out += ["", "## Exit reasons", "", "| Setup | " + " | ".join(REPORTED_EXIT_REASONS) + " |",
            "|---|" + "---|" * len(REPORTED_EXIT_REASONS)]
    for setup, s in r["setups"].items():
        out.append(f"| {setup} | " + " | ".join(str(s["exit_reasons"].get(k, 0)) for k in REPORTED_EXIT_REASONS) + " |")
    out += ["", "## Random-entry baseline", "",
            "| Setup | Runs | Seed | Runs with trades | Runs with stale marks | Sharpe p50 | Sharpe p95 "
            "| Expectancy p50 | Expectancy p95 |",
            "|---|---|---|---|---|---|---|---|---|"]
    for setup, s in r["setups"].items():
        rnd = s["random_entry"]
        out.append(
            f"| {setup} | {rnd['runs']} | {rnd['seed']} | {rnd['runs_with_trades']} "
            f"| {_cell(rnd.get('runs_with_stale_position_marks'))} | {_cell(rnd['sharpe']['p50'])} "
            f"| {_cell(rnd['sharpe']['p95'])} | {_cell(rnd['expectancy']['p50'])} | {_cell(rnd['expectancy']['p95'])} |"
        )
    spy = r["baselines"]["spy_buy_and_hold"]
    out += ["", "## Baselines", "",
            f"- SPY buy-and-hold: total return {_cell(spy.get('total_return'))}, Sharpe {_cell(spy.get('sharpe'))}, "
            f"max drawdown {_cell(spy.get('max_drawdown'))}"]
    for name, ctx in r["baselines"]["context"].items():
        out.append(
            f"- {name} (context only): total return {_cell(ctx.get('total_return'))}, Sharpe {_cell(ctx.get('sharpe'))}, "
            f"max drawdown {_cell(ctx.get('max_drawdown'))}, trades {_cell(ctx.get('trades'))}"
            + (f" — {ctx['note']}" if ctx.get("note") else "")
        )
    sv = r["survivorship"]
    out += ["", "## Survivorship coverage", "",
            f"- Delisted names included: {sv['delisted_names_included']} of {sv['inactive_common_stock_candidates']} "
            f"inactive common-stock candidates in the export (coverage {_cell(sv['coverage_fraction'])})",
            f"- Delisted names ever in the volatile universe: {_cell(sv['delisted_names_ever_in_universe'])}",
            f"- Coverage thin: {'yes' if sv['thin'] else 'no'}", f"- {sv['caveat']}"]
    out += ["", "## Tuning grid (in sample, all ten configurations)", "",
            "| Configuration | Trades | Expectancy | Sharpe | Max DD | Total return | Run ID | >= 100 trades |",
            "|---|---|---|---|---|---|---|---|"]
    for row in r["grid_in_sample"]:
        out.append(
            f"| {row['config_id']} | {row['trades']} | {_cell(row['expectancy'])} | {_cell(row['sharpe'])} "
            f"| {_cell(row['max_drawdown'])} | {_cell(row['total_return'])} | {_cell(row['backtest_run_id'])} "
            f"| {'yes' if row['meets_min_trades'] else 'no'} |"
        )
    if "diagnostics" in r:
        out += _diagnostics_markdown(r["diagnostics"])
    out += ["", "## Caveats", ""] + [f"- {text}" for text in r["caveats"]]
    return "\n".join(out) + "\n"


# ---- runner entry (backtest only) ---------------------------------------------------------------

def _trading_sessions(start: date, end: date) -> tuple[date, ...]:
    days, day = [], start
    while day <= end:
        if is_trading_day(day):
            days.append(day)
        day += timedelta(days=1)
    return tuple(days)


def _rank_signals(signals: Sequence[StrategySignal]) -> tuple[StrategySignal, ...]:
    """Every ELIGIBLE signal, grouped by signal session and ranked within it (setup A by lowest RSI(2),
    B by range bottom, ties by symbol). Not capped: the engine, given this order, fills the free slots."""
    groups: dict[date, list[StrategySignal]] = {}
    for signal in signals:
        if signal.data_as_of is not None:
            groups.setdefault(signal.data_as_of.date(), []).append(signal)
    ranked: list[StrategySignal] = []
    for day in sorted(groups):
        ranked.extend(order_candidates(groups[day], len(groups[day])))
    return tuple(ranked)


def _session_signal_counts(signals: Sequence[StrategySignal], cap: int) -> Counter:
    """Per signal session, the strategy's entry rate for the random-entry baseline: its ranked signals,
    at most `cap` (the most the strategy could enter in one session)."""
    counts = Counter(s.data_as_of.date() for s in signals if s.data_as_of is not None)
    return Counter({day: min(count, cap) for day, count in counts.items()})


def _in_window(signals: Sequence[StrategySignal], start: date, end: date) -> tuple[StrategySignal, ...]:
    return tuple(
        s for s in signals
        if s.data_as_of is not None and start <= next_trading_session(s.data_as_of.date()) <= end
    )


def load_bars(
    provider, symbols: Iterable[str], *, start: date, end: date,
) -> dict[str, tuple[HistoricalBar, ...]]:
    """Every symbol's bars in [start, end] as the provider knows them at the end of `end`; a symbol with
    none is left out. Shared by the report runner and the daily candidates so both read bars alike."""
    end_of_data = datetime.combine(end, time(23, 59, 59), tzinfo=timezone.utc)
    bars: dict[str, tuple[HistoricalBar, ...]] = {}
    for symbol in sorted(set(symbols)):
        found = provider.bars(symbol=symbol, start=start, end=end, as_of=end_of_data)
        if found:
            bars[symbol] = found
    return bars


def replay_universe(
    config: VolatileSwingConfig, start: date, end: date, *, universe: Mapping[date, Any],
    earnings: Mapping[str, tuple[date, ...]], covered: Collection[str], provider, benchmark: str,
    screening_config, on_evaluation=None,
) -> tuple[tuple[str, ...], ReplayResult | None]:
    """Drive the scanner over [start, end]: every symbol the universe screen kept in any session of the
    window, through `replay_signals` with the warm-up the backtest uses. Returns (scanned symbols, replay);
    the replay is None when no symbol was eligible. The one place the scanner is driven for volatile_swing:
    the backtest (`run_configuration`) and the forward daily candidates both call it, so they cannot drift."""
    scan_symbols = tuple(sorted({
        symbol for day, session in universe.items() if start <= day <= end for symbol in session.eligible
    }))
    if not scan_symbols:
        return scan_symbols, None
    strategy = VolatileSwingStrategy(config, universe=universe, earnings=earnings, earnings_covered=covered)
    replay = replay_signals(
        strategy=strategy, provider=provider, symbols=scan_symbols, start=start, end=end,
        history_start=warmup_start(start), screening_config=screening_config, benchmark_symbol=benchmark,
        on_evaluation=on_evaluation,
    )
    return scan_symbols, replay


def run_configuration(
    config: VolatileSwingConfig, label: str, start: date, end: date, *, universe: Mapping[date, Any],
    earnings: Mapping[str, tuple[date, ...]], covered: Collection[str], provider, bars: Mapping[str, Any],
    benchmark: str, screening_config, snapshot_hash: str, initial_cash: Decimal, conn=None,
    on_evaluation=None, engine_overrides: Mapping[str, Any] | None = None,
):
    """Replay and backtest one configuration over [start, end]; returns (result, kept signals, engine config).

    Shared by the report runner, the Step 5 in-sample sweep and the v2 negative control. Only bars the
    `provider` returns for the window are used, so a provider clamped to the in-sample end keeps
    out-of-sample bars out entirely. `engine_overrides` replaces engine configuration fields (the v2
    control's entry order, clamped-limit slippage and drawdown limit); none keeps v1 behaviour."""
    scan_symbols, replay = replay_universe(
        config, start, end, universe=universe, earnings=earnings, covered=covered, provider=provider,
        benchmark=benchmark, screening_config=screening_config, on_evaluation=on_evaluation,
    )
    signals: tuple[StrategySignal, ...] = ()
    if replay is not None:
        signals = _rank_signals(_in_window(replay.signals, start, end))
    traded = tuple(sorted({benchmark, *(s for s in scan_symbols if s in bars)}))
    engine_config = volatile_swing_backtest_configuration(
        config, start_date=start, end_date=end, symbols=traded, initial_cash=initial_cash,
        benchmark_symbol=benchmark,
    )
    if engine_overrides:
        engine_config = replace(engine_config, **engine_overrides)
    result = run_strategy_backtest(
        strategy_id=STRATEGY_ID, signals=signals, configuration=engine_config, data_provider=provider,
        conn=conn, history_start=warmup_start(start),
        run_context={"snapshot_hash": snapshot_hash, "configuration": label,
                     "profile_hash": profile_hash(screening_config)},
        preserve_signal_order=True,
    )
    return result, signals, engine_config


def run_volatile_swing_report(
    *, strategy_config_path: Path | str | None, symbols: Sequence[str],
    in_sample: tuple[date, date], out_of_sample: tuple[date, date], initial_cash: Decimal,
    data_source: str, snapshot_path: Path | str | None, asset_meta_path: Path | str,
    earnings_csv_path: Path | str, frozen_config_ids: Sequence[str] = (), benchmark: str = "SPY",
    random_runs: int = DEFAULT_RANDOM_RUNS, random_seed: int = DEFAULT_RANDOM_SEED,
    universe_options: Mapping[str, Any] | None = None, screening_config_path: Path | str | None = None,
    env: Mapping[str, str] | None = None, now: datetime | None = None, conn=None,
    raw_snapshot_path: Path | str | None = None,
) -> dict[str, Any]:
    """Run every setup out of sample, the ten grid configurations in sample, and the baselines.
    `raw_snapshot_path` replaces the default `<stem>.raw<suffix>` unadjusted snapshot.

    Returns the `build_report` dict. A backtest whatever `strategy_controls.volatile_swing.mode` says: it
    reads only the scanner settings and never reaches a paper book. `frozen_config_ids` (at most one per
    setup) applies those grid points to the OOS run; empty uses the configuration file as written, each
    setup judged on its own."""
    base = load_volatile_swing_config(strategy_config_path)
    if not base.enabled:
        raise BacktestError("strategy 'volatile_swing' is disabled in the strategy configuration")
    in_start, in_end = in_sample
    oos_start, oos_end = out_of_sample
    if not (in_start < in_end < oos_start < oos_end):
        raise BacktestError("windows must satisfy in-sample start < in-sample end < out-of-sample start < end")
    frozen: dict[str, VolatileSwingConfig] = {}
    for config_id in frozen_config_ids:
        setup = setup_of_grid_id(config_id)
        if setup in frozen:
            raise BacktestError(f"more than one frozen configuration for setup {setup}")
        frozen[setup] = grid_configuration(base, config_id)
    if not frozen:
        frozen = {setup: replace(base, enabled_setups=(setup,)) for setup in base.enabled_setups}

    names = tuple(sorted({s.strip().upper() for s in symbols if s.strip()}))
    benchmark = benchmark.strip().upper()
    if not names or not benchmark:
        raise BacktestError("at least one symbol and a benchmark are required")
    asset_meta = load_asset_meta(asset_meta_path)
    # The same early-end policy as the fetch, the sweep and the out-of-sample checks
    # (`volatile_swing_step7.early_end_exempt_symbols`): every candidate, active or delisted, may end before the
    # last session or have no bars. A narrower policy here would refuse, at report time, a snapshot those
    # steps accepted, after the out-of-sample ledger was already reserved.
    delisted = tuple(
        symbol for symbol in names if symbol in asset_meta and not asset_exclusions(asset_meta[symbol])
    )
    snapshot_args: dict[str, Any] = dict(
        data_source=data_source, symbols=tuple(sorted({*names, benchmark})), start=in_start, end=oos_end,
        env=env, now=now or datetime.now(timezone.utc), delisted=delisted,
    )
    snapshot = acquire_snapshot(snapshot_path=snapshot_path, adjustment="split", **snapshot_args)
    price_snapshot = acquire_snapshot(
        snapshot_path=(raw_snapshot_path if raw_snapshot_path is not None
                       else price_basis_snapshot_path(snapshot_path)),
        adjustment=PRICE_BASIS_ADJUSTMENT, **snapshot_args,
    )
    provider = AlpacaHistoricalDataProvider(snapshot)
    bars = load_bars(provider, {*names, benchmark}, start=snapshot.fetch_start, end=oos_end)
    if benchmark not in bars:
        raise BacktestError(f"no bars for benchmark {benchmark}")
    price_bars = load_bars(
        AlpacaHistoricalDataProvider(price_snapshot), names, start=price_snapshot.fetch_start, end=oos_end,
    )

    earnings, covered = load_earnings_dates(earnings_csv_path)
    stock_bars = {s: b for s, b in bars.items() if s != benchmark}
    universe = screen_universe(
        _trading_sessions(in_start, oos_end), stock_bars, asset_meta, price_bars_by_symbol=price_bars,
        **dict(universe_options or {}),
    )
    screening_config = load_screening_config(screening_config_path)

    def universe_symbols(start: date, end: date) -> tuple[str, ...]:
        return tuple(sorted({
            symbol for day, result in universe.items() if start <= day <= end for symbol in result.eligible
        }))

    def run_setup(config: VolatileSwingConfig, label: str, start: date, end: date):
        """Replay and backtest one configuration over a window; returns (result, kept signals, engine config)."""
        return run_configuration(
            config, label, start, end, universe=universe, earnings=earnings, covered=covered, provider=provider,
            bars=bars, benchmark=benchmark, screening_config=screening_config, snapshot_hash=snapshot.content_hash,
            initial_cash=initial_cash, conn=conn,
        )

    spy = spy_buy_and_hold(provider, oos_start, oos_end, symbol=benchmark)
    setup_figures: dict[str, dict[str, Any]] = {}
    for setup in sorted(frozen):
        label = next((cid for cid in frozen_config_ids if setup_of_grid_id(cid) == setup), f"base_{setup}")
        result, signals, engine_config = run_setup(frozen[setup], label, oos_start, oos_end)
        figures = summarize_backtest(result.backtest_result, result.metrics)
        figures["configuration"] = label
        counts = _session_signal_counts(signals, frozen[setup].max_open_positions)
        figures["random_entry"] = random_entry_baseline(
            universe, {s: bars[s] for s in engine_config.symbols if s in bars}, counts, runs=random_runs,
            seed=random_seed, config=engine_config, strategy_config=frozen[setup], setup=setup,
            history_start=warmup_start(oos_start),
        )
        setup_figures[setup] = figures

    grid: dict[str, dict[str, Any]] = {}
    for config_id in GRID_IDS:
        result, _, _ = run_setup(grid_configuration(base, config_id), config_id, in_start, in_end)
        row = summarize_backtest(result.backtest_result, result.metrics)
        row.pop("exit_reasons", None)
        grid[config_id] = row

    context: dict[str, dict[str, Any]] = {
        "equal_weight_universe": equal_weight_universe_buy_and_hold(universe, stock_bars, oos_start, oos_end),
        "mean_reversion": _mean_reversion_context(
            strategy_config_path, base, universe_symbols(oos_start, oos_end), provider, bars, benchmark,
            screening_config, oos_start, oos_end, initial_cash,
        ),
    }
    survivorship = survivorship_coverage(asset_meta, stock_bars, in_start, oos_end, universe=universe)
    return build_report(
        strategy_config=base, in_sample=in_sample, out_of_sample=out_of_sample, setups=setup_figures, spy=spy,
        context=context, survivorship=survivorship, grid=grid, frozen_config_ids=frozen_config_ids,
        data={"provider": snapshot.provider, "snapshot_hash": snapshot.content_hash,
              "price_adjustment": snapshot.adjustment, "symbols": len(names),
              "screen_price_snapshot_hash": price_snapshot.content_hash,
              "screen_price_adjustment": price_snapshot.adjustment,
              "price_floor_basis": price_floor_basis(price_snapshot.adjustment)},
    )


def _mean_reversion_context(
    config_path: Path | str | None, base: VolatileSwingConfig, symbols: tuple[str, ...], provider, bars,
    benchmark: str, screening_config, start: date, end: date, initial_cash: Decimal,
) -> dict[str, Any]:
    """`mean_reversion` over the same dates on the volatile universe's names (context only)."""
    try:
        strategy = build_strategy("mean_reversion", config_path)
    except BacktestError as exc:
        return {"status": "unavailable", "reason": str(exc), "trades": 0}
    scan = tuple(s for s in symbols if s in bars)
    signals: tuple[StrategySignal, ...] = ()
    if scan:
        signals = replay_signals(
            strategy=strategy, provider=provider, symbols=scan, start=start, end=end,
            history_start=warmup_start(start), screening_config=screening_config, benchmark_symbol=benchmark,
        ).signals
    engine_config = BacktestConfiguration(
        start_date=start, end_date=end, symbols=tuple(sorted({benchmark, *scan})), initial_cash=initial_cash,
        slippage_bps=base.slippage_bps, benchmark_symbol=benchmark,
    )
    result = run_strategy_backtest(
        strategy_id="mean_reversion", signals=signals, configuration=engine_config, data_provider=provider,
        history_start=warmup_start(start),
    )
    summary = summarize_backtest(result.backtest_result, result.metrics)
    return {
        "status": "ok", "trades": summary["trades"], "total_return": summary["total_return"],
        "sharpe": sharpe_ratio(daily_returns(equity_curve(result.backtest_result))),
        "max_drawdown": summary["max_drawdown"], "backtest_run_id": summary["backtest_run_id"],
        "note": MEAN_REVERSION_NOTE,
    }

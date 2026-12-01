# Volatile-Stock Swing Mean-Reversion Strategy — Build Plan

**Status:** Proposed (2026-11-28). Steps 1–5 are implemented as offline code, tests
and runbooks and are pending the operator's real-data runs (the inactive-asset
probe, the Alpaca fetch, the in-sample sweep, the freeze commit and the single
out-of-sample run); section 5.1 is unfilled. Step 6 (paper wiring) is not started
and `volatile_swing` stays at `mode: backtest`.
**Stage:** Research only. The strategy is added at `mode: backtest` and stays
there until this plan's acceptance gate passes. The global
`activation_stage` in `config/strategies.yaml` does not change.
**Scope:** Historical backtesting on daily bars of a long-only strategy that
buys liquid, volatile US stocks when they are short-term oversold and sells
the rebound, holding 1–10 sessions. If the gate passes, the strategy moves
through the existing paper stages 3–7 and trades autonomously on Alpaca paper
only. Live (real-money) trading is out of scope and stays governed by
[ADR 0010](adr/0010-automated-live-trading.md). Nothing here is financial
advice.

## 1. Goal

Answer one question with evidence: **does buying oversold dips in the most
volatile liquid US stocks, and selling the rebound within days, make money
after costs, out of sample, and beat both SPY and random entries into the
same stocks?**

If it does, run it as an autonomous paper strategy and confirm that live paper
fills match the backtest's cost assumptions.

## 2. Current state

| Capability | Where | State |
|---|---|---|
| Daily-bar engine (no future data, next-session limit entry, ATR stop/target, costs, gap-through stop at the open, stop-first on ambiguous bars) | `backtesting/engine.py` | Done. See gaps 3–6 |
| Alpaca daily-bar snapshot fetch | `backtesting/alpaca_history.py`, [`runbooks/strategy-backtesting.md`](runbooks/strategy-backtesting.md) | Done |
| Strategy contract, safety gates, backtest adapter, metrics | `strategies/contracts.py`, `strategies/safety_gates.py`, `strategies/backtest_adapter.py`, `strategies/strategy_metrics.py` | Done |
| Existing dip-buyer | `strategies/mean_reversion.py` (z-score ≤ −2, RSI(14) < 30, above SMA 200, 1.5×ATR stop, 10-day hold) | Done, `mode: paper`, no backtest report on record. Not volatility-targeted |
| Earnings dates | `strategies/earnings_surprise.py` (`load_earnings_csv`), [`runbooks/intraday-gap-earnings-csv.md`](runbooks/intraday-gap-earnings-csv.md) | Done |
| In-sample grid, committed freeze, run-once out-of-sample ledger | Intraday-gap Step 7 tooling | Done for `earnings_gap_intraday` only |
| Paper books, 3% daily-loss pause, kill switch | `config/paper_books.yaml`, `config/execution.yaml` | Done |

### Gaps

1. **Survivorship bias.** The backtest universe is an operator-supplied list of
   symbols that exist today (`strategy_backtest_runner.py`). Delisted symbols
   are absent, which flatters a volatile-stock strategy most of all.
2. **No volatility-ranked universe screen.** Nothing ranks stocks by ATR% per
   session.
3. **No signal exits.** The engine exits on stop, gap, time, target, and
   partial profit only. It cannot sell at the next open when a close-based
   condition becomes true.
4. **Trailing stop is always on.** The engine ratchets the stop up every bar
   (`engine.py`), which would silently turn the fixed 3×ATR stop into a
   trailing stop. A target is also always set (`initial_target_multiple`).
5. **No position-count or per-symbol cap** in `BacktestConfiguration`.
6. **Default costs are zero** (`slippage_bps = 0`), and stop fills cost the
   same as any other fill.
7. **No random-entry baseline.**
8. **Run-once tooling is intraday-gap specific.**

## 3. Decisions

Settled with the operator on 2026-11-28.

| # | Decision | Choice |
|---|---|---|
| D1 | Fit with the system | New strategy family through the existing gates: backtest → tune → frozen single out-of-sample run → paper stages 3–7. No standalone bot |
| D2 | Holding horizon | Swing, 1–10 sessions, daily bars. Intraday is out of scope (pattern-day-trader rule, real-time data); it could be a later, separate family |
| D3 | Money | Alpaca paper only. Real money needs ADR 0010 acceptance and its owner gates |
| D4 | Direction | Long only. No shorting |
| D5 | Capital assumption | About $25,000 |
| D6 | Strategy identity | New `volatile_swing`. `mean_reversion` is left unchanged and used as a context baseline |
| D7 | "Volatile" and liquid | US common stocks only (no ETFs, leveraged products, or ADRs in v1); price ≥ $10; 20-session average dollar volume ≥ $25M; 14-day ATR as a percentage of price in the **top 20%** of eligible stocks that session |
| D8 | Setups | Two, pre-registered. A: oversold snap-back. B: range reversion. A volatility-squeeze breakout is out of scope |
| D9 | Exits | Fixed 3×ATR broker-held stop (no trailing, no target), the setup's signal exit at the next open, and a 5-session time stop |
| D10 | Earnings | No entry when an earnings date falls inside the maximum holding window |
| D11 | Data and split | Alpaca daily bars. In-sample 2018-01-01 to 2023-12-31. Out-of-sample 2024-01-01 to the freeze date, evaluated once |
| D12 | Sizing | Risk 0.75% of equity per trade (entry to stop); at most 6 open positions; at most 10% of equity per symbol |
| D13 | Entry orders | Day limit for the next session at the signal day's close. An unfilled order is skipped, never chased |
| D14 | Survivorship | Add Alpaca inactive (delisted) assets that have historical bars. Fall back to today's list plus the caveat if coverage is thin. Every report states how many delisted names were included. Paid point-in-time data only if results look promising |
| D15 | Tuning grid | 10 configurations (section 4.4). Winner = best in-sample Sharpe among configurations with ≥ 100 trades. All 10 are reported |
| D16 | Baselines | Gate: SPY buy-and-hold and 200 random-entry runs. Context: `mean_reversion` and equal-weight buy-and-hold of the volatile universe |
| D17 | Paper cadence | Scan at about 16:30 ET on final daily bars; entries and exits submitted before the next 09:30 open; stops rest at the broker as GTC from entry fill. The operator activates the scheduler |
| D18 | Circuit breaker | A 10% peak-to-trough drawdown of the `volatile_swing` paper book blocks new entries until the operator re-enables it. Exits and stops keep working. The existing 3% daily-loss pause and kill switch stay |
| D19 | Paper soak exit | At least 3 months and 30 round trips; per-fill paper slippage within the backtest assumption; paper expectancy not below zero |
| D20 | Engine changes | Opt-in `signal_exit` and `trailing_stop: false` settings, both off by default. Existing strategies' results stay byte-identical (regression test) |
| D21 | Costs | Base `slippage_bps` 10 per side (confirmed 2026-11-28), set in the `volatile_swing` config only; the engine default stays 0. Stop-triggered exits, including gap-through stops, pay 2× the base slippage |
| D22 | Documentation | This plan and an `INDEX.md` entry. No new ADR; ADR 0010 is unchanged |
| D23 | Who runs what | The operator runs every credentialed step: Alpaca fetches, the tuning sweep, the out-of-sample run, scheduler activation. Claude writes the commands and runbook entries |
| D24 | Asset classification | An operator-exported, versioned CSV of Alpaca assets (symbol, name, exchange, status, captured_at). ETFs, ETNs, leveraged or inverse products, and ADRs are excluded by name pattern, exchange, and status. A symbol missing from the CSV is excluded |

## 4. Strategy specification (v1)

All indicators are computed by Python from completed daily bars available at
the decision time. No value is read from a bar after the signal session.

### 4.1 Universe screen (per session)

1. US common stock; not an ETF, ETN, leveraged or inverse product, or ADR.
2. Close ≥ $10.
3. 20-session average of close × volume ≥ $25,000,000.
4. At least 220 sessions of history (enough for every indicator below).
5. ATR(14) / close ranks in the top 20% of stocks that pass 1–4 that session.

### 4.2 Setup A — oversold snap-back

- Entry signal: RSI(2) < `rsi2_entry` (grid), **or** close below the lower
  20-session Bollinger band (2 standard deviations).
- Signal exit: close above the `exit_sma_days`-session simple moving average
  (grid); sell at the next open.

### 4.3 Setup B — range reversion

- Range: highest high and lowest low of the prior 20 sessions.
- Steady range: neither the 20-session high nor low changed over the last 5
  sessions, and the range width is at most 3 × ATR(14). (Fixed, not tuned.)
- Entry signal: close in the bottom `range_entry_fraction` of the range
  (grid).
- Signal exit: close at or above the range midpoint, or the range top (grid);
  sell at the next open.

### 4.4 Tuning grid (D15)

| Setup | Parameter | Values |
|---|---|---|
| A | `rsi2_entry` | 5, 10, 15 |
| A | `exit_sma_days` | 3, 5 |
| B | `range_entry_fraction` | 0.10, 0.20 |
| B | `range_exit` | `midpoint`, `top` |

That gives 6 + 4 = 10 configurations. Fixed for all: the D7 screen, the 3×ATR
stop, the 5-session time stop, and D12 sizing.

### 4.5 Guards

- Earnings exclusion (D10), using the operator's earnings CSV. A symbol with no
  earnings coverage for the window is excluded, not assumed clear.
- No new entry in a symbol already held.
- When more signals arrive than open slots, take the lowest RSI(2) first (A)
  or the closest to the range bottom (B); ties by symbol for determinism.

### 4.6 Sizing and entry

- Shares = floor(0.75% × equity / (entry limit − stop)), then capped so the
  position is at most 10% of equity, and skipped if fewer than 1 share.
- At most 6 open positions across both setups.
- Entry: day limit at the signal close for the next session (D13).

### 4.7 Exits

Checked in this order each session, matching the engine's existing rules:

1. Open at or below the stop → exit at the open (`STOP_GAP`), 2× slippage.
2. Low at or below the stop → exit at the stop, 2× slippage.
3. Signal exit set on the prior close → exit at the open.
4. Held 5 sessions → exit at the open.

There is no target and no trailing stop.

## 5. Build steps

One PR per step, written test-first. Each PR passes `nox -s ci`. PRs that touch
safety-critical modules also pass `nox -s safety_typecheck`. The PR summary
lists the exact sessions and results.

### Step 1 — Universe and volatility screen

- Probe and document Alpaca inactive-asset coverage: how many delisted US
  common stocks 2018–2026 have daily bars. Record the method and counts here.
  **Status:** probed 2026-11-29 by the operator. The method is in
  [`runbooks/strategy-backtesting.md`](runbooks/strategy-backtesting.md#probe-inactive-asset-coverage-volatile-swing-step-1).
  Counts:
  - 1,093 inactive symbols in `data/alpaca-assets.csv` (captured
    2026-11-29T07:08:23Z) pass the common-stock rules.
  - A deterministic sample of 300 (`--limit 300`) was probed for the window
    2018-01-01 to 2026-11-28. 139 have daily bars in the window (46.3%) and 161
    have none.
  - Extrapolated, about 500 delisted names would enter the backtest. Coverage is
    partial, so every report keeps the survivorship caveat (D14).
- A point-in-time screen implementing section 4.1, returning the eligible and
  ranked set per session with exclusion reasons.
- Tests: no future bars used; ranking deterministic; delisted symbols stop
  being eligible after their last bar.

### Step 2 — `volatile_swing` scanner

- `strategies/volatile_swing.py` with setups A and B, the earnings guard, and
  slot ordering, emitting the existing `StrategySignal` contract.
- `volatile_swing` config block and `strategy_controls` entry at
  `mode: backtest`. The loader refuses any other mode until Step 6 (test this).
- Must pass `test_strategies_package_has_no_llm_touching_import`.
- **Status:** implemented, pending operator run (offline tests pass; the
  real-data run is Step 5). The loader refuses any mode but `backtest`.

### Step 3 — Engine options and costs

- Opt-in `signal_exit` and `trailing_stop: false`, an option to disable the
  target, a maximum-open-positions cap, a per-symbol notional cap, and a
  stop-fill slippage multiplier. Every option defaults to current behaviour.
- Regression test: `momentum_breakout`, `mean_reversion`, and `event_catalyst`
  fixture runs produce byte-identical results and run IDs.
- New options enter the configuration hash only when set, so existing run IDs
  do not change.
- **Status:** implemented, pending operator run (offline tests pass; the
  byte-identical regression is pinned in `tests/unit/test_backtest_engine_golden.py`).

### Step 4 — Baselines and report

- SPY buy-and-hold over the same dates.
- Random-entry baseline: 200 seeded runs that enter random eligible
  stock-sessions from the same screen, at the same rate as the strategy, with
  identical exits, sizing, and costs. Report the 50th and 95th percentiles of
  Sharpe and expectancy.
- Context baselines: `mean_reversion` on the same dates and equal-weight
  buy-and-hold of the volatile universe.
- Report: per-setup metrics, exit-reason breakdown, survivorship coverage, and
  every grid configuration's in-sample result.
- **Status:** implemented, pending operator run (offline tests pass; the report
  has only been produced from fixture data).

### Step 5 — Tuning, freeze, and single out-of-sample run

- Generalise the intraday-gap grid, freeze, and run-once ledger tooling (or
  reuse it behind a strategy key) for `volatile_swing`.
- The operator runs the fetch, the in-sample sweep, commits the freeze, and
  runs out of sample once. Results are recorded in section 5.1.
- A runbook section with the exact commands.
- **Status:** implemented, pending operator run. The tooling is
  `backtesting/volatile_swing_step7.py` (entry `scripts/volatile_swing_step7.py`):
  `fetch`, `sweep`, `check-freeze` and `oos`, with the winner rule (best in-sample
  Sharpe among configurations with at least 100 trades, per setup; no winner means
  no freeze template), the committed-file check and the run-once ledger. The exact
  commands are in
  [`runbooks/strategy-backtesting.md`](runbooks/strategy-backtesting.md#volatile_swing-tuning-freeze-and-single-out-of-sample-run-volatile-swing-step-5).
  The operator runs them; Claude does not.

#### 5.1 Step 5 results

Not yet run.

| Setup | Frozen commit | Parameters | OOS run ID | Trades | Expectancy | Sharpe | Max DD | Random p95 Sharpe | Verdict |
|---|---|---|---|---|---|---|---|---|---|

### Step 6 — Paper wiring (only after the gate passes)

- Allow `mode: paper` for `volatile_swing`.
- The 10% strategy circuit breaker (D18) on its paper book.
- The D17 cadence through the existing paper bridge, with GTC broker-held
  stops per ADR 0010 A3.
- Stage progression 3 → 7 per [`runbooks/strategy-paper-testing.md`](runbooks/strategy-paper-testing.md),
  ending with the D19 soak.

## 6. Acceptance gate (out of sample, after costs)

Each setup is judged on its own. A setup passes only if all of these hold:

- At least 100 out-of-sample trades.
- Positive expectancy per trade after costs.
- Sharpe above SPY buy-and-hold over the same period.
- Sharpe above the 95th percentile of the 200 random-entry runs.
- Maximum drawdown ≤ 20% of equity.
- No open position valued at a stale close (a session with no bar for a held
  symbol, such as a delisted name). This is a data-validity condition, not a
  performance threshold: with a stale mark, every figure above is unreliable.

The context baselines are reported but do not decide the gate.

## 7. Safety boundaries

- New modules live under `strategies/` and `backtesting/`, with no model calls.
- `volatile_swing` starts at `mode: backtest`; the loader refuses `paper`
  until Step 6 lands after the gate passes.
- Steps 1–5 add no broker call, model call, or scheduler entry.
- Every credentialed action is operator-run (D23).
- Real-money trading is out of scope.

## 8. Risks

| Risk | Mitigation |
|---|---|
| Survivorship bias inflates results | Inactive Alpaca assets (D14); coverage stated in every report; forward paper soak is free of it |
| Edge is just volatile-stock exposure, not the entry | Random-entry baseline at the 95th percentile |
| Overfitting | 10 pre-registered configurations; chronological split; single out-of-sample run; all configurations reported |
| Slippage on volatile names | Liquidity floor; 10 bps base; 2× on stop fills; soak checks real slippage |
| Overnight gaps through the stop | Gap-through fills at the open; earnings exclusion; wide stop sized into position size |
| Catching a falling knife in a crash | 6-position cap; per-symbol cap; 3% daily pause; 10% circuit breaker |
| Engine changes alter other strategies | Opt-in options; byte-identical regression test |
| Small paper sample | Soak checks execution and costs, not profitability |

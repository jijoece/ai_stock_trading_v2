# Runbook: Historical strategy backtesting

Replays a deterministic strategy scanner over daily-bar history and backtests the
resulting signals with the existing engine. Research only: no broker, no paper
order, no model call, no scheduler. Nothing here is financial advice. Design and
decisions: [`../historical-backtesting-plan.md`](../historical-backtesting-plan.md).

## Run it

```bash
# Offline, synthetic data (pipeline check; says nothing about any real market)
python3 -m trading_research.cli backtest-strategy --strategy momentum_breakout \
  --symbols AAA,BBB,CCC --start 2023-01-03 --end 2024-12-31 --initial-cash 100000 \
  --data-source fixture --db /tmp/backtest.sqlite3

# Real Alpaca daily bars. The first run fetches and writes the snapshot; later runs
# read only the snapshot, offline.
python3 -m trading_research.cli backtest-strategy --strategy momentum_breakout \
  --symbols SYM1,SYM2 --start 2022-01-03 --end 2025-12-31 --initial-cash 100000 \
  --data-source alpaca --snapshot data/backtests/mb-2022-2025.snapshot.json \
  --split-date 2024-12-31 --cost-grid 0,10,25
```

Fetching needs `ALPACA_MARKET_DATA_API_KEY` and `ALPACA_MARKET_DATA_API_SECRET`.
They are read only when the snapshot file does not exist yet; with an existing
snapshot no credential is read. Only run a fetch when you mean to: it calls the
market-data API (the paper broker is never touched).

| Option | Meaning |
|---|---|
| `--strategy` | `momentum_breakout` or `mean_reversion` (see "Strategy limits"). `event_catalyst` is refused. |
| `--symbols` | Your explicit universe. The benchmark is added automatically. |
| `--snapshot` | Snapshot file: read if present, otherwise fetched once and written. Required for `alpaca`. |
| `--benchmark` | Relative-strength and benchmark-return reference. Default `SPY`. |
| `--slippage-bps`, `--fee-per-order` | Cost model for the primary run. |
| `--cost-grid 0,10,25` | Re-run at each slippage level and report them side by side. |
| `--split-date` | Report the window up to the date and the window after it separately. A signal belongs to the window its entry session falls in, so one generated at the close of the split date is out-of-sample. Each window keeps the indicator warm-up bars that precede it. |
| `--min-trades` | Round trips below this are flagged `INSUFFICIENT_SAMPLE`. Default 30. |
| `--max-drawdown-fraction` | Engine drawdown circuit-breaker limit, in (0,1). Default 0.15. A different value changes the run identity and adds a caveat to the report; a loose limit (for example 0.99) lets a losing run keep trading, so use it to see what the breaker was hiding, not as a result to quote. |
| `--price-adjustment` | `split` (default), `raw` or `all`. Recorded in the snapshot and run identity. |
| `--screening-config` | Alternative screening thresholds. Default `config/screening.yaml`. |
| `--db` | SQLite file for the `backtest_*` tables. Default: the configured research database. |

The command prints one JSON report (sorted keys) and exits 0, or prints
`{"error": {...}}` and exits 2. Error text is sanitized: it never contains
credentials or raw provider output.

## Reading the report

- `run` / `data`: the run ID, strategy version and config hash, and the snapshot
  SHA-256. The same inputs give the same run ID, metrics and report bytes. A
  different snapshot gives a different run ID even when the signals are identical.
- `screening_profile`: which gates were `EVALUATED` and which were `NOT_EVALUATED`.
  Market cap, fundamentals, halts, spread, earnings blackout and similar gates have
  no point-in-time history here, so they are not applied. A symbol that passes the
  backtest screen is not thereby production-eligible.
- `signals`: evaluations and `status_counts` (these sum to `evaluations`), plus
  `reason_code_counts`. One evaluation carries several reason codes, so reason-code
  counts do not sum to the evaluation total.
- `summary`: strategy return next to `benchmark_return`, drawdown, exposure and round
  trips. `sample.status` is `INSUFFICIENT_SAMPLE` until `--min-trades` is met.
- `summary.risk_breaker` (also on every cost row and split window): whether the engine's
  drawdown breaker blocked entries. The engine re-reads the session's opening equity at every
  open and blocks a new entry while it is at or beyond the limit (15% by default) from the
  run's peak. It does not latch: open positions can recover and later entries can fill, but the
  peak never resets, so a run holding no positions cannot recover. `tripped` and `warning` are
  set only when the engine actually rejected entries for `DRAWDOWN_LIMIT` (`entries_blocked`).
  Timing separates the two cases: `first_blocked_session`, `last_blocked_session` and
  `blocked_sessions` bound the blocked period; `resumed` is true when a buy filled after the
  first block (`first_fill_after_block`, `entries_after_block`). That is history only: a run can
  resume and then breach again, so `resumed` with `recovered` false means the breaker was active
  at the final open, and the warning says so. `recovered` is read from the engine's per-session opening state, not
  from fills: it is true when a session opened inside the limit after the last breached one
  (`last_breach_session`, `recovered_on`), even if no entry filled again because no signal
  came or later signals were rejected for other reasons; the warning then limits the halt to
  the blocked sessions and notes the impaired base. When `resumed` and `recovered` are both
  false, or `resumed` is true and `recovered` is false, opening drawdown was still at the limit on
  the final session and the run is
  impaired: read `last_fill_session`, since return, exposure and trade counts after the first
  blocked entry measure the halt, not the strategy, and a multi-year headline figure may
  describe only the months before it. Prefer windows that start fresh (`--split-date`) in
  every case. `first_close_at_limit`,
  `closes_at_limit` and `share_of_closes_at_limit` count closing drawdowns at the limit; the
  breaker reads the next open, so a close at the limit that recovers, or falls on the final
  session, blocks nothing. Such a run has `tripped: false` and an `observation` instead.
- `split`: use only `in_sample` for configuration tuning; judge on `out_of_sample`.
- `cost_sensitivity`: the same signals at each slippage level.
- `caveats`: always read them. They include survivorship bias, daily-bar limits and
  the stop-first assumption.

## Strategy limits

- **Share-price cap.** `config/screening.yaml` caps `max_share_price` at 25.0. With the
  default thresholds, symbols trading above that are screened out on every session and
  produce no signals. Pass `--screening-config` to use different thresholds; the
  thresholds used are written to `screening_profile`.
- **`mean_reversion`.** It requires a point-in-time catalyst/SEC-risk snapshot that no
  backtest input supplies, so every evaluation is `INCOMPLETE`
  (`missing_catalyst_risk_data`) and no signal is produced. This is deliberate: treating
  missing risk data as "no risk" is what the scanner forbids.
- **Relative strength.** The symbol's 20-session return minus the benchmark's, over the
  same sessions, using only bars known at that session's close.

## Rules for using results

- A single run is not evidence for changing `activation_stage` in
  `config/strategies.yaml`. Moving to `STAGE_3_DAILY_READ_ONLY_CANDIDATE_LIST` is an
  operator decision based on out-of-sample results with an adequate sample.
- Never tune thresholds on the out-of-sample window.
- Fixture data is synthetic. Do not quote its numbers as performance.

## Probe inactive-asset coverage (volatile-swing Step 1)

Operator-run. It answers one question for [`../volatile-swing-plan.md`](../volatile-swing-plan.md)
(D14): how many delisted US common stocks have Alpaca daily bars between 2018 and
today. Only the `fetch` step calls Alpaca (market-data GET; no broker, no order
endpoint) and it reads `ALPACA_MARKET_DATA_API_KEY` / `ALPACA_MARKET_DATA_API_SECRET`
from the environment when you run it. The other steps are offline. Claude never runs
this; record the counts in the plan's Step 1 section yourself.

The asset export is `data/alpaca-assets.csv`
(columns `symbol,name,exchange,status,class,tradable,marginable,shortable,fractionable,attributes,captured_at`,
from Alpaca `GET /v2/assets`, `us_equity`, active and inactive). Alpaca has no ETF or ADR
flag, so `trading_research.backtesting.volatile_universe` excludes by exchange
(NASDAQ, NYSE, AMEX only), status, and name patterns (ETF, ETN, Fund, Trust, ProShares,
Direxion, 2x/3x, Ultra, Leveraged, Inverse, ADR, ADS, Depositary, plus warrants, rights,
units, notes, preferred). A symbol that is not an exchange ticker (1–5 capitals with an
optional one- or two-letter class suffix such as `BRK.B`) is excluded as `non_ticker_symbol`.
That covers CUSIP-style escrow and CVR placeholders (`004ESC018`), `_DELISTED` aliases, and
preferred lines (`AHL.PRD`), which the bars API rejects or which are not common stock. A
symbol absent from the export, or whose rows disagree, is
excluded.

```bash
# 1. Offline: inactive candidates that pass the common-stock rules. Add --limit 300 for a
#    deterministic, evenly spread sample first (each symbol is one API call, ~0.35 s apart).
.venv/bin/python3 scripts/probe_inactive_asset_coverage.py candidates \
  --assets-csv data/alpaca-assets.csv --out /tmp/inactive-candidates.txt

# 2. OPERATOR ONLY, credentialed: fetch daily bars per candidate; writes per-symbol
#    first/last/bar counts. Provider error text is never stored, only the exception type.
.venv/bin/python3 scripts/probe_inactive_asset_coverage.py fetch \
  --candidates /tmp/inactive-candidates.txt --start 2018-01-01 --end 2026-11-28 \
  --out /tmp/inactive-coverage.json

# 3. Offline: count candidates with bars in the window.
.venv/bin/python3 scripts/probe_inactive_asset_coverage.py summarize \
  --candidates /tmp/inactive-candidates.txt --coverage /tmp/inactive-coverage.json \
  --start 2018-01-01 --end 2026-11-28
```

Both output files refuse to overwrite. `summarize` prints `candidates`, `probed`,
`with_bars_in_window`, `without_bars_in_window` and `coverage_fraction`. If a sample was
probed, say so when recording the counts. Thin coverage means the report keeps the
survivorship caveat (plan D14); it is not a code decision.

The screen itself (`screen_session` / `screen_universe`) is offline and reads only bars
dated on or before the session; each symbol's exclusion reasons are stable codes
(`unknown_asset`, `ambiguous_asset_rows`, `not_us_equity_class`, `unsupported_exchange`,
`unsupported_status`, `non_common_stock_name`, `non_ticker_symbol`, `no_bar`, `price_below_minimum`,
`dollar_volume_below_minimum`, `insufficient_history`, `not_top_volatility`).

## volatile_swing scanner and config (volatile-swing Step 2)

`config/strategies.yaml` has a `volatile_swing:` block and
`strategy_controls.volatile_swing: {mode: backtest}`. The strategy is not in
`SUPPORTED_STRATEGIES` or the selector. The first five keys are the tuning grid.
`enabled_setups` (`[A]`, `[B]` or `[A, B]`) lets one grid configuration run a single
setup; when both are enabled and both fire, setup A wins.

**Modes (Step 6A.1, plan amendment A1).** The controls entry accepts `backtest`,
`shadow` or `paper` and the same settings as the other strategies; `live` is refused,
and a strategy stage past the global `activation_stage` is refused. A missing entry or
`mode` means `backtest`. The loaded controls are in `StrategyConfig.research_controls`,
not `controls`, so the existing `strategy-paper-cycle` never acts on a `volatile_swing`
signal. The committed mode stays `backtest` and the committed global stage is unchanged;
moving either is the operator's config change, never a task's.

**Paper parameters (unvalidated).** The committed values are setup A = `A_rsi15_sma5`
(`setup_a_rsi2_entry: 15`, `setup_a_exit_sma_days: 5`) and setup B =
`B_frac0.20_midpoint`. Setup A lost money in sample and setup B never reached 100 trades
(plan section 5.1); the out-of-sample gate has not been run.

**Config hashes.** Moving `setup_a_rsi2_entry` from 10 to 15 changes the `volatile_swing`
block's `configuration_hash` and the whole-file `config_hash`. A later `sweep` or report
therefore records a new configuration hash, and the setup B grid runs (which keep the
file's setup A values in their signal hash) get new run IDs than the 2026-12-03 sweep.
The freeze binding `strategy_config_sha256` leaves out the five grid keys, so this
change alone does not move it; changing any other `volatile_swing` setting does. The
other strategies' hashes and run IDs are unaffected.

The scanner (`strategies/volatile_swing.py`) is evaluated as of `context.now`: bars
not yet available are ignored, and indicators read a bounded trailing window. The
signal carries the setup and exit rule as reason codes (`setup:A`,
`signal_exit:close_above_sma_5`, `signal_exit:range_midpoint`, `signal_exit:range_top`)
and, for setup B, the range exit level frozen at the signal (`exit_level`).
Earnings coverage is per holding window (`earnings_inputs` over `load_earnings_csv` rows,
then `earnings_window_covered`): a report date from the signal session through
`maximum_holding_days + 1` trading sessions later blocks entry, and otherwise the window
must lie between two consecutive recorded reports at most `MAX_REPORT_GAP_DAYS` (130)
calendar days apart. A symbol with no row, a window before its first or after its last
recorded report, or a window inside a longer gap (a missed quarter) is excluded, never
assumed clear. Thin coverage shows up as `earnings_not_covered` exclusions in the reason
codes; a CSV that only covers recent quarters leaves earlier windows without entries.

## Engine options for volatile_swing (volatile-swing Step 3)

`BacktestConfiguration` has opt-in options, all defaulting to the legacy behaviour and
added to the configuration hash only when non-default (existing run IDs do not change;
`tests/unit/test_backtest_engine_golden.py` pins momentum_breakout, mean_reversion and
event_catalyst results captured before the change): `trailing_stop=False` (the stop is
never ratcheted), `use_target=False` (no target), `max_open_positions` (extra entries are
rejected as `MAX_OPEN_POSITIONS`), `max_symbol_equity_fraction` (caps position notional)
and `stop_slippage_multiplier` (scales `slippage_bps` on `STOP` and `STOP_GAP` exits only).
`EntrySignal.signal_exit` is a close-based rule judged after each close the position is
held through, including the entry session's close, and executed at the next open with
reason `SIGNAL_EXIT`. Exit order per session: `STOP_GAP`, `STOP`, `SIGNAL_EXIT`, time.
`volatile_swing_backtest_configuration()` builds the engine configuration (10 bps base
slippage, 2x on stop exits, fixed ATR stop, no target) from the `volatile_swing:` block;
the engine's own `slippage_bps` default stays 0. When several signals compete for the last
slot in one session the engine takes them in `signal_id` order unless they carry the opt-in
`EntrySignal.entry_priority` (lower first; added to the signal-set hash only when set).
`run_strategy_backtest(..., preserve_signal_order=True)` sets it from the order of the
supplied signals; the volatile_swing runner passes each session's signals ranked by
`order_candidates` and uncapped, so free slots go to the best-ranked candidates that fill.

## Baselines, gate and report for volatile_swing (volatile-swing Step 4)

`trading_research.backtesting.volatile_swing_report.run_volatile_swing_report()` is the
backtest-only runner entry (it is not in `SUPPORTED_STRATEGIES` and has no CLI flag, so
the generic `backtest-strategy` reports are unchanged). It calls
`load_volatile_swing_config` for the scanner settings (a backtest whatever the
configured mode), then reads only a
snapshot (`data_source="fixture"` offline, or `"alpaca"` with an operator-fetched
snapshot), `data/alpaca-assets.csv` and the earnings CSV. For each setup it runs the
out-of-sample window; it also runs all ten grid configurations (`GRID_IDS`, e.g.
`A_rsi10_sma5`, `B_frac0.20_midpoint`) in sample, SPY buy-and-hold, the seeded
random-entry baseline (200 runs by default, seed derived by SHA-256 so it reproduces
anywhere), `mean_reversion` and the equal-weight universe as context. `render_json` and
`render_markdown` give the deterministic report files.

Report contents: per-setup metrics, exit reasons (`SIGNAL_EXIT`, `STOP`, `STOP_GAP`,
`TIME`), survivorship coverage (delisted names included and a thin-coverage caveat),
the ten in-sample results, and the gate verdict from `evaluate_gate()` per setup: at
least 100 trades, expectancy above zero after costs, Sharpe above SPY, Sharpe above the
random-entry 95th percentile, maximum drawdown at most 20%, and no stale position marks
(`no_stale_position_marks`: `summarize_backtest` reports `missing_position_bars`, the
sessions on which an open position had no bar and was valued at its last close, typically
a delisted name left open; it must be zero). A missing value fails its check. A grid
configuration with any stale mark cannot be the in-sample winner. Sharpe is the sqrt(252)-annualised mean over sample standard deviation of
consecutive-session equity returns, risk-free rate zero, computed identically for the
strategy, SPY and every random run. The context baselines never decide the gate.
Running it against real data (fetch, sweep, freeze, single out-of-sample run) is
operator-only and belongs to Step 5.

## volatile_swing tuning, freeze and single out-of-sample run (volatile-swing Step 5)

**The operator runs every command in this section. Claude does not run any of them**: the
fetch is credentialed, the sweep and the out-of-sample run decide the strategy's fate, and
committing the freeze is the operator's act. The tooling is
`trading_research.backtesting.volatile_swing_step7` (entry `scripts/volatile_swing_step7.py`);
it reuses the lock, atomic write and `committed_revision` helpers of
`intraday_gap_step7`, and leaves the earnings-gap CLI and ledger unchanged. It is not wired
to the generic `backtest-strategy` command, the selector or the paper bridge; it is a
backtest whatever the configured `volatile_swing` mode. Plan:
[`../volatile-swing-plan.md`](../volatile-swing-plan.md) Step 5. Research output only,
not financial advice.

Windows (fixed by the plan): in-sample 2018-01-01 to 2023-12-31; out-of-sample 2024-01-01
to the freeze date. Pick the freeze date first: a session that has already closed, on or
after 2024-01-01, and the day you will commit the freeze.

```bash
export FREEZE_DATE=YYYY-MM-DD    # the closed session that ends the out-of-sample window
```

**(a) Fetch the Alpaca snapshot** (OPERATOR ONLY, credentialed; Alpaca market-data GET, no
broker or order endpoint; reads `ALPACA_MARKET_DATA_API_KEY` / `ALPACA_MARKET_DATA_API_SECRET`
from the environment). One call per symbol, about 0.35 s apart, so a full export takes a
long time and nothing is written until it finishes. It takes the common-stock candidates
of `data/alpaca-assets.csv` (active and delisted) plus SPY. Any candidate may end before
the last session or have no bars; it is kept or skipped, never fatal. That covers delisted
names and "active" listings that stopped trading, such as stale SPACs or halted names; both
are a delisting in a backtest. SPACs are also excluded by name. Only the benchmark (SPY) must
have a bar on the last closed session. The file is never overwritten.

The fetch requests Alpaca's consolidated `sip` feed by default (`--feed sip`, printed in the
result). The `iex` feed, the client's default elsewhere, starts on 2020-07-27 and carries
only IEX's share of volume, which would cut the in-sample window short and shrink every
dollar-volume figure the universe screen reads. The free plan refuses only recent SIP data,
and the freeze date is already closed.

The fetch writes two files: the split-adjusted snapshot (`--snapshot`), which drives
signals and returns, and its unadjusted companion beside it (`<name>.raw.json`, here
`volatile-swing.snapshot.raw.json`). The universe screen's `$10` close and dollar-volume
rules read only the companion, so a split after a session cannot change that session's
eligibility. For example, a stock at $2 that later reverse-splits 1:10 would read $20 in
adjusted history. `fetch` refuses if either file exists. `sweep` and `oos` refuse if
either is missing, and the frozen file binds both hashes (`snapshot_hash`,
`price_snapshot_hash`).

```bash
.venv/bin/python3 scripts/volatile_swing_step7.py fetch \
  --assets-csv data/alpaca-assets.csv \
  --snapshot data/backtests/volatile-swing.snapshot.json \
  --start 2018-01-01 --freeze-date "$FREEZE_DATE"
```

**(a2) Earnings dates** (OPERATOR ONLY for `fetch`: SEC EDGAR over the network with the
configured contact User-Agent, `sec.user_agent_contact`; no key, no broker). The earnings
guard needs report dates for every symbol from before the in-sample start, which the
intraday-gap earnings CSV (FMP free plan, about one year) cannot supply. `scripts/volatile_swing_earnings.py`
reads them from SEC Form 8-K and 8-K/A filings with Item 2.02 ("Results of Operations"):
the report date is the New York date of the filing's acceptance. `fetch` saves each
symbol's 8-K history back to `--since` (default 2017-01-01), including the older filing
pages the main submissions document leaves out, under `data/raw/sec-history/`. It can run
during the snapshot fetch with `--assets-csv` (every candidate), and resumes: rerun it until
it exits `0` with `complete: true` (exit `3` means work is left). Symbols the SEC ticker
index does not know (`no_cik`, usually delisted or renamed) are permanent gaps. `build`
(offline) writes the date-only CSV (`symbol,report_date,source,captured_at`) for the
snapshot's symbols. A symbol without a file or without an Item 2.02 8-K gets no row and is
never assumed clear, so it takes no entries; that includes most delisted names, foreign
filers (6-K, not 8-K) and ETFs. The index maps today's tickers, so a recycled ticker can
carry another company's dates; each raw file records the SEC entity name for audit.
`sweep` and `oos` accept this CSV or the intraday-gap CSV as `--earnings-csv`.
The backtest is not point in time for earnings: a window counts as covered by the first
report filed after it, which stands in for the scheduled date a live run reads from
`--upcoming-earnings-csv` but was not necessarily announced by the signal session. The
report states this in its caveats; treat eligibility and trade counts as optimistic.

```bash
.venv/bin/python3 scripts/volatile_swing_earnings.py fetch --assets-csv data/alpaca-assets.csv
.venv/bin/python3 scripts/volatile_swing_earnings.py build \
  --snapshot data/backtests/volatile-swing.snapshot.json --end "$FREEZE_DATE"
```

**(b) In-sample sweep** (offline; reads the local snapshot, never fetches). It runs the ten
pre-registered configurations (`A_rsi{5,10,15}_sma{3,5}`, `B_frac{0.10,0.20}_{midpoint,top}`)
over 2018-01-01 to 2023-12-31 only: the data provider is clamped to the in-sample end, so
no later bar is read even though the snapshot runs to the freeze date. It writes
`volatile-swing-tuning.json` and `.md` (all ten results, always) and, only if some setup
has a winner, `volatile-swing-frozen.template.json`. A setup's winner is its best in-sample
Sharpe among configurations with at least 100 trades; if none qualifies the result is
`no winner` for that setup, and if neither setup has one no template is written and
nothing can be frozen (record that in section 5.1).

```bash
.venv/bin/python3 scripts/volatile_swing_step7.py sweep \
  --snapshot data/backtests/volatile-swing.snapshot.json \
  --assets-csv data/alpaca-assets.csv \
  --earnings-csv data/volatile-swing-earnings.csv \
  --freeze-date "$FREEZE_DATE" \
  --report-dir reports/volatile-swing
```

**(c) Commit the freeze.** Review the template; delete a setup only if you decline to
freeze it. The file binds, by SHA-256, the snapshot and its unadjusted companion, the asset CSV, the earnings CSV, the
symbol set and every non-grid strategy setting the sweep ran under, plus both windows.
Never tune on, or look at, out-of-sample results before this commit.

```bash
cp reports/volatile-swing/volatile-swing-frozen.template.json config/volatile-swing-frozen.json
git add config/volatile-swing-frozen.json
git commit -m "Freeze volatile_swing parameters before the out-of-sample run"
.venv/bin/python3 scripts/volatile_swing_step7.py check-freeze \
  --frozen-params config/volatile-swing-frozen.json
```

`check-freeze` fails unless the file is tracked and has no staged or unstaged change; the
`oos` command applies the same rule and refuses otherwise.

**(d) The single out-of-sample run.** Windows, configurations and every input binding come
from the committed frozen file; the command refuses a snapshot, CSV, symbol set or
strategy configuration that differs from the frozen one. Each setup is reserved in
`config/volatile-swing-frozen.oos-ledger.json` (under an exclusive lock, status `pending`)
before anything is written, then marked `committed` after the report is written. There is
one out-of-sample run per setup: a committed setup is refused for any second run, even an
identical one or a different seed or configuration. A `pending` entry (an interrupted run)
can only be completed by the identical run. Run it once.

```bash
.venv/bin/python3 scripts/volatile_swing_step7.py oos \
  --frozen-params config/volatile-swing-frozen.json \
  --snapshot data/backtests/volatile-swing.snapshot.json \
  --assets-csv data/alpaca-assets.csv \
  --earnings-csv data/volatile-swing-earnings.csv \
  --report-dir reports/volatile-swing-oos
git add config/volatile-swing-frozen.oos-ledger.json
git commit -m "Record the volatile_swing out-of-sample run"
```

The report (`volatile-swing-oos-report.json` and `.md`) holds per-setup metrics, exit
reasons, the random-entry and SPY baselines, survivorship coverage (delisted names
included and the thin-coverage caveat) and the plan section 6 gate verdict. The report
files and the empty `config/volatile-swing-frozen.oos-ledger.lock` are git-ignored; the
frozen file and the ledger are the committed record. The run does not change
`activation_stage`, and a single run is not evidence for changing it.

**(e) Fill plan section 5.1.** Operator-only; the plan keeps "Not yet run." until you do.
Add one row per setup to the table under "5.1 Step 5 results" in
[`../volatile-swing-plan.md`](../volatile-swing-plan.md), then replace "Not yet run." with the
date of the run. Read the values from the report and the ledger:

```bash
jq '.runs' config/volatile-swing-frozen.oos-ledger.json     # run ID, frozen commit, config, verdict
jq '.setups | map_values({trades, expectancy, sharpe, max_drawdown, random_p95: .random_entry.sharpe.p95})' \
  reports/volatile-swing-oos/volatile-swing-oos-report.json
jq '.gate' reports/volatile-swing-oos/volatile-swing-oos-report.json
```

(Without `jq`, open the Markdown report.) The columns are setup, frozen commit
(`frozen_parameters_commit`), parameters (`config_id`), OOS run ID, trades, expectancy,
Sharpe, max drawdown, random-entry p95 Sharpe and the verdict.

## Snapshot files

Keep snapshots local: they are Alpaca market data and this repository is public.
`data/backtests/.gitignore` ignores `*.snapshot.json` and the result databases.

A snapshot holds the symbols, date range (including warm-up history before `--start`),
adjustment, bars, a content hash (the data identity) and an integrity hash that also covers
the fetch time. Reading it recomputes both and refuses a file that was altered, including one
whose fetch time alone was edited. Snapshots written before the integrity hash existed are
refused as malformed; move them aside and refetch. The file is never overwritten; to refetch,
move it aside. A snapshot
whose provider, adjustment, symbols or date coverage does not match the request is
refused rather than silently reused. So is one fetched before every session up to `--end`
had closed (for example an `--end` of today fetched before the close): the missing
sessions would otherwise stay missing while the report names the full range. Every requested
symbol must also have a bar on the last session that had closed at fetch time, both when
fetching and when reusing a snapshot; a symbol with no bar there fails closed. Move the
file aside and refetch.

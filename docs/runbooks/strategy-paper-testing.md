# Runbook: Strategy paper testing (activation stages 3–5)

Forward-tests `momentum_breakout` and `mean_reversion` on data they have not seen.
Stage 3 lists candidates, stage 4 tracks hypothetical outcomes, stage 5 runs the
local simulated paper book. No broker, no model call, no scheduler. Nothing here is
financial advice. Design and decisions: [`../paper-testing-plan.md`](../paper-testing-plan.md).
`volatile_swing` has its own commands, book and
[daily cadence](#volatile_swing-daily-cadence-and-stage-switches).

Stage 6 (supervised Alpaca paper) and stage 7 (multi-day soak) for the other strategies
are not covered here; use [`alpaca-paper-operations.md`](alpaca-paper-operations.md) and
[`paper-soak-campaign.md`](paper-soak-campaign.md). `volatile_swing` has its own
[stages 6 and 7](#stages-6-and-7-for-volatile_swing-alpaca-paper-broker-held-stops).

## Gates

Every command refuses to run below its stage, and only you move the stage, by a
reviewed edit of `strategy_candidate_selection.activation_stage` in
`config/strategies.yaml` that cites the backtest evidence. The shipped value is
`STAGE_2_HISTORICAL_BACKTEST`, so nothing below runs until you change it.

| Command | Needs at least | Writes |
|---|---|---|
| `strategy-candidates` | `STAGE_3_DAILY_READ_ONLY_CANDIDATE_LIST` | `strategy_signals` |
| `strategy-shadow-update` | `STAGE_4_SHADOW_RECOMMENDATION_TRACKING` | `strategy_shadow_outcomes` |
| `strategy-shadow-report` | none (read-only) | nothing |
| `paper-book-run-strategy-cycle` | `STAGE_5_LOCAL_PAPER_BOOK` | paper-book tables, `paper_book_strategy_links`, `paper_book_decision_strategy_controls` |

`paper_book_decision_strategy_controls` stores, per risk decision (approved, resized or
rejected), the strategy controls it was evaluated under: mode, stage, allowlist, capital
and risk budgets and signal validity, plus their `controls_hash`. Trace an order intent
through its `risk_decision_id` to see which `strategies.yaml` settings authorised it.
The cycle report shows the same `strategy_controls_hash` on each persisted outcome.

All tables written by these commands are append-only (database triggers reject
UPDATE and DELETE). Each command also refuses a session that has not closed yet.

Move the stage back one step to roll back (plan section 5). A stage change is not
needed to stop: pause with `shadow-pause`/`shadow-kill`, or leave the commands unrun.

## Stage 3: daily candidate list

```bash
python -m trading_research.cli strategy-candidates --as-of 2026-11-02 \
  --symbols SYM1,SYM2 --data-source alpaca --snapshot data/forward/2026-11-02.snapshot.json
```

Run after the close, once per session. It evaluates that one session through the
same replay function the backtest uses, stores every evaluation (all statuses) and
prints the shortlist. Re-running a session is a no-op. If the same session is run
against different data, it fails with `CANDIDATES_CONFLICT` instead of overwriting.

- Fetching a snapshot needs `ALPACA_MARKET_DATA_API_KEY` and
  `ALPACA_MARKET_DATA_API_SECRET`; with an existing snapshot no credential is read.
- Eligibility uses the **backtest screening profile** (daily-bar gates only). The
  production screener needs live filings and quotes that this command does not
  fetch, so `production_screening_status` is stored as `NOT_EVALUATED`. A signal
  passing here is not production-eligible.
- `mean_reversion` stays `INCOMPLETE` without a catalyst/SEC-risk snapshot.

### Stage 3 for `volatile_swing`

`volatile_swing` (unvalidated; built without the out-of-sample gate under
[plan](../volatile-swing-plan.md) amendment A1, Alpaca paper only) has its own command,
because its universe is screened per session from the operator's asset export, not
passed as a symbol list. **The operator runs it**; a task never does, because the first run
for a session fetches Alpaca data with credentials.

Gate: `strategy_controls.volatile_swing.mode` must be `shadow` or `paper` and both the
global `activation_stage` and the strategy's stage must be `STAGE_3_DAILY_READ_ONLY_CANDIDATE_LIST`
or later. The committed config stays at `backtest` / `STAGE_2_HISTORICAL_BACKTEST`, so the
command refuses until you edit `config/strategies.yaml` (a reviewed change, never a task's).

```bash
python -m trading_research.cli volatile-swing-candidates --as-of 2026-12-04 \
  --assets-csv data/alpaca-assets.csv --earnings-csv data/volatile-swing-earnings.csv \
  --upcoming-earnings-csv data/forward/upcoming-earnings-2026-12-04.csv \
  --data-source alpaca --snapshot data/forward/volatile-swing-2026-12-04.snapshot.json
```

Run after the close, once per session, with one snapshot file per session (`--feed sip` is the
default). The CLI is a `trading_research.cli` subcommand; `scripts/volatile_swing_step7.py` is the
separate Step 5 tuning entry and does not take this command.

- **Upcoming earnings calendar (needed for any entry).** The earnings guard treats a holding
  window as covered only when a recorded report falls after it. The SEC CSV holds filed reports
  only, so for the current session it can never show one, and without a calendar every otherwise
  eligible signal is blocked with `earnings_not_covered` (the output's caveats say so). Pass your
  own calendar of scheduled report dates in the same four-column format
  (`symbol,report_date,source,captured_at`, `report_date` = the scheduled date). It is read point
  in time: only dates after `--as-of` are used, and every row must have been captured no later than
  the run and at most 14 days before `--as-of`, otherwise the command refuses. A scheduled date
  inside the holding window blocks the entry with `earnings_in_holding_window`. The backtest is
  unchanged and still uses filed dates only.

- **Data and runtime.** The first run for a session fetches about 290 sessions of daily bars
  (the screen's 220-session minimum plus the 60-bar ATR window, plus warm-up) for SPY and every
  common-stock candidate in the export, active or delisted: one request per symbol, about 0.35 s
  apart. It fetches twice: the split-adjusted snapshot (`--snapshot`) for history, ATR and
  signals, and its unadjusted companion beside it (`<name>.raw.json`) that alone feeds the
  screen's `$10` close and dollar-volume rules, as in the backtest. Alpaca applies every split
  known at fetch time, so without the companion a later reverse split would rescale an earlier
  session's close. With the current export (5,872 candidates) that is at least 70 minutes, and
  nothing is written until each fetch finishes. Each file is then written once; rerunning the
  same command reads both and touches no credential or network. If the free plan refuses recent SIP data
  right after the close, the fetch fails for SPY and writes nothing; run it later or the next
  morning before 09:30 ET.
- **What it evaluates.** The same pieces as the backtest: `screen_universe` for the session
  (US common stock, price >= $10, 20-day dollar volume >= $25M, 220 sessions, top 20% by ATR%),
  then the scanner through `replay_universe`, the function the backtest also drives, so a session's
  signals equal the backtest's. The backtest screening profile (`config/screening.yaml`:
  `max_share_price`, `max_realized_volatility`, ...) applies too, as in the backtest, and can
  leave the universe narrower than the plan's screen alone; see `reason_code_counts`
  (`screener_gate_failed:<gate>`).
- **Output.** JSON with the universe size and exclusion counts, status and reason-code counts, how
  many evaluations were recorded or already stored, and `eligible_signals` ranked by
  `order_candidates` (setup A by lowest RSI(2), then setup B closest to the range bottom; ties by
  symbol), each with its limit, stop, signal-exit rule and, for B, `exit_level`. The ranking is not
  capped to the six open positions.
- **Storage.** Every evaluation, whatever its status, is appended to `strategy_signals` in
  `data/volatile-swing-paper.sqlite3` (override with `--db`), a database apart from the research
  database, so `strategy-shadow-update` and `paper-book-run-strategy-cycle` never read these rows.
  Each record binds the snapshot hash, the screening profile hash and an input hash over the bars
  and the earnings dates the evaluation read.
- **Reruns.** A session is recorded once per scanner configuration. A rerun that reproduces the
  stored evaluations adds nothing. Any difference (a revised bar or report date, another earnings
  CSV that changes a signal, a changed asset export) fails with `CANDIDATES_CONFLICT` and writes
  nothing; appending a later quarter's report date is harmless.
- Research output only; not financial advice. No order or intent is created.

## Stage 4: shadow tracking

```bash
python -m trading_research.cli strategy-shadow-update --as-of 2026-11-03 \
  --data-source alpaca --snapshot data/forward/2026-11-03.snapshot.json
python -m trading_research.cli strategy-shadow-report --strategy momentum_breakout \
  --bands data/forward/phase0-bands.json
```

`strategy-shadow-update` runs the backtest engine's own rules over the bars after
each unresolved ELIGIBLE signal (next-session limit fill, stop before target, holding
limit, costs: `--slippage-bps` defaults to 10). Outcomes are per share and
hypothetical. A signal gets one `PROGRESS` row per update while open and one
`TERMINAL` row when it closes, is never filled or is rejected.

`--bands` is a JSON file you write from the Phase 0 go/no-go note:

```json
{"momentum_breakout": {"expectancy": {"low": "0.002", "high": "0.02"},
                       "win_rate": {"low": "0.4", "high": "0.6"}}}
```

Metrics are `fill_rate`, `round_trips`, `expectancy`, `win_rate`, `maximum_drawdown`
and `average_holding_sessions`. Each is `WITHIN`, `BELOW`, `ABOVE`, `NO_BAND`, or
`INSUFFICIENT_SAMPLE` until at least 20 evaluated sessions and 15 eligible signals
exist. The report never changes a stage.

## Stage 5: local simulated paper book

Prerequisites, all in a config copy you pass with `--paper-books-config` (the shipped
`config/paper_books.yaml` stays disabled):

- `paper_books.enabled: true` and `paper_books.lifecycle.enabled: true`;
- `lifecycle.exits.enabled: true`, so signal exits are evaluated;
- `lifecycle.pending_orders.expire_after_market_days: 2` or more. A strategy intent
  is created after the close and filled by the next session's lifecycle, so the
  shipped value of 1 would cancel it first; the command refuses a shorter expiry;
- `lifecycle.trailing_stop`, `lifecycle.breakeven` and `lifecycle.partial_profit` all
  disabled. They run on per-position lifecycle state that only the scheduled-integration
  path creates, so a strategy fill would silently never get them; the command refuses
  rather than pretend. A strategy position keeps its own signal's stop, target and
  holding period;
- the BASELINE book not enabled for external submission, and the ENHANCED book
  disabled. The lifecycle that runs first processes every enabled book (and queues
  external submissions for an externally enabled one), so the command validates all of
  this before it fetches data or touches the lifecycle, and refuses otherwise.

```bash
python -m trading_research.cli paper-book-run-strategy-cycle --as-of 2026-11-03 \
  --data-source alpaca --snapshot data/forward/2026-11-03.snapshot.json \
  --paper-books-config /path/to/paper_books.stage5.yaml
```

Daily order: `strategy-candidates`, `strategy-shadow-update`, then this command, all
for the same closed session.

Per session the command (1) runs the existing lifecycle against snapshot prices: it
fills or expires earlier pending entries, exits open positions, snapshots,
reconciles and checks the daily-loss and drawdown breakers; then (2) sends that
session's stored ELIGIBLE signals through the unchanged risk and intent code.

Things to know:

- **Forward only.** The command mutates one book, so it refuses a `--as-of` earlier than
  work the book already holds (a lifecycle run or an order created later). Re-running the
  latest session is fine. An order is only ever worked by a lifecycle run strictly after
  its creation, so a rerun of the creating session cannot fill it at the price the
  decision was made from.
- **Invalidated entries.** If the next session's simulated fill is at or below the
  signal's own stop, the entry is cancelled unfilled (`INVALID_STRATEGY_STOP`, as the
  backtest rejects it) instead of being filled and stopped out at once.
- **Size.** A signal never sets its size. The proposal is 1% of the book's equity
  divided by the distance from the signal's limit to its own stop; `risk.py` then
  caps it. A risk rejection creates no intent and is stored as a risk decision.
  Pending entries already count toward `max_open_positions` (the later fill does not
  re-check it) and toward the daily new-notional cap.
- **Exits.** A position opened from a signal is exited by that signal's stop, target
  and holding period. The generic fixed-percent stop no longer tightens the stop, and
  the config-wide holding limit no longer applies. Without a signal target the
  generic profit target is used, where the backtest uses an ATR-based one.
  `volatile_swing` positions follow their own exits (below), not these.
- **Lifecycle before entries.** Entries are only evaluated when the lifecycle
  processed and reconciled the BASELINE book (`MATCHED`) with no failure reason. Otherwise
  the command creates no risk decision, claim, reservation, intent or link, reports
  `entries.blocked` with the reasons, and exits non-zero; fix the cause and rerun.
- **First session.** The shipped risk section requires a daily-loss baseline from a
  previous snapshot. Its absence is a lifecycle failure ("start-of-day equity baseline
  is unavailable"), so the first session creates no entries and exits non-zero. Run the
  command one session ahead of the first session whose signals you want.
- **Concurrent runs.** Each entry is registered under the database write lock, only if
  the book's cash, orders, fills and pause state are unchanged since its risk decision;
  otherwise it is re-decided against the committed state (and skipped with
  `SKIPPED_RISK_STATE_CHANGED` if the book keeps changing). The daily new-notional limit
  counts every BUY intent already committed for the day.
- **Fills differ from shadow.** The paper book fills on a later session at a
  simulated price near that session's close. The shadow tracker fills at the next
  session's limit. Compare the two before reading either as evidence.
- **Retries.** Running the same session twice creates no second intent or link
  (`SKIPPED_ALREADY_PROCESSED`).
- **Stops.** Breaker pauses follow the existing resume procedure in
  [`paper-book-operations.md`](paper-book-operations.md). The command also refuses to
  run while the shadow system is paused or killed.
- Only `--experiment-policy BASELINE_ONLY` exists. An AI-overlay arm is a separate
  decision.

### Stage 5 for `volatile_swing`

`volatile_swing` (unvalidated, [plan](../volatile-swing-plan.md) amendment A1) has its own
local simulated book: `config/paper_books.volatile_swing.yaml` with
`data/volatile-swing-paper.sqlite3`. **The operator runs it**, and moves
`activation_stage`, the strategy's stage to `STAGE_5_LOCAL_PAPER_BOOK` and its mode to
`paper` in a reviewed change to `config/strategies.yaml`.

```bash
python -m trading_research.cli volatile-swing-paper-cycle --as-of 2026-12-04 \
  --data-source alpaca --snapshot data/forward/volatile-swing-2026-12-04.snapshot.json
```

Run it after `volatile-swing-candidates` for the same session; it can read that snapshot.

- **Separate book.** It reads only `volatile_swing` signals recorded under the current
  scanner configuration, in the scanner's ranking order. It refuses a database whose book
  holds anything else, and `paper-book-run-strategy-cycle` never reads these signals and
  refuses this book. Do not run other `paper-book-*` commands against this config or database.
- **Size and slots.** $25,000 starting cash; floor(0.75% x equity / (limit - stop)),
  capped at 10% of equity, skipped under one share; at most 6 positions with pending
  entries counted. A symbol held or pending gets no second entry.
- **First session.** As above, it only records the daily-loss baseline and exits non-zero.
- **Breakers.** A 3% daily loss or a 10% peak-to-trough drawdown pauses new entries; exits
  keep being evaluated. After reviewing, the operator resumes with the current time:

  ```bash
  python -c 'from datetime import datetime, timezone
  from trading_research.paper_books import safety_pause
  from trading_research.storage.database import session
  with session("data/volatile-swing-paper.sqlite3") as conn:
      safety_pause.resume(conn, book_id="BASELINE", operator="YOUR_NAME",
                          reason="WHY", at=datetime.now(timezone.utc))'
  ```

  In this cycle, a resume made while the drawdown was at or beyond 10% measures the next
  drawdown from the equity at the resume; otherwise a book in cash could never trade again.
  Resume before running the next session: a resume applies only to sessions that close
  after it.
- **Kill switch.** The shadow pause and kill state is read from this book's own database.
  One recorded in the research database does not reach it; run `shadow-pause` or
  `shadow-kill` with `RESEARCH_DATABASE_PATH=data/volatile-swing-paper.sqlite3` too.
  While paused or killed the cycle does not run at all, so no exit is processed either;
  the first run after it replays the missed sessions (see below).

#### `volatile_swing` exits

The lifecycle replays each open position's completed daily bars since its entry, in the
backtest's order (plan D9). On every session after the entry session:

| Order | Condition | Sale | Slippage | Decision, first reason |
|---|---|---|---|---|
| 1 | open at or below the signal's stop | at the open | 20 bps | `EXIT_STOP_LOSS`, `STOP_GAP` |
| 2 | low at or below the stop | at the stop | 20 bps | `EXIT_STOP_LOSS`, `HARD_OR_TRAILING_STOP` |
| 3 | signal exit true on an earlier close | at the open | 10 bps | `EXIT_SIGNAL`, `SIGNAL_EXIT` |
| 4 | held 5 sessions | at the open | 10 bps | `EXIT_MAX_HOLDING_PERIOD`, `MAXIMUM_HOLDING_PERIOD` |

- The stop is the signal's `initial_stop_reference` (3 x ATR). It never moves, and there
  is no profit target; the book config's generic stop, target, trailing, breakeven and
  partial-profit settings never reach these positions.
- The signal exit is the signal's own rule: setup A, close above the 5-session SMA;
  setup B, close at or above the frozen `exit_level`. It is tested on every close the
  position is held through, the entry session's included. When true, the run records
  `SIGNAL_EXIT_PENDING` with reason `SIGNAL_EXIT` and sells nothing; the next session's
  run sells at that session's open, unless the stop comes first.
- Slippage is `slippage_bps` and `stop_slippage_multiplier` from the `volatile_swing`
  block of `config/strategies.yaml`. It is built into the exit's fill price, so exit
  fills show `slippage_usd` 0 and the book's slippage metric counts entries only.
- A manual exit request stored in this book's database sells at that run's close less base
  slippage, unless a rule above already sold the position. `paper-book-exit-request` loads
  the shared `config/paper_books.yaml`, so it is not set up for this book.

#### Backtest parity: what still differs

Exit session and reason match the backtest for the same bars and entry session
(`tests/unit/test_volatile_swing_paper_exits.py`). These do not match:

- **Entry fills.** The backtest fills when the next session's low reaches the limit, at
  the lower of open and limit plus 10 bps. The paper book fills only if that session's
  close, plus about 15 bps, is at or below the limit, and then also debits 10 bps as a
  separate slippage entry. So it takes fewer entries (a dip that recovers by the close is
  missed), usually different ones, and pays more to enter.
- **Size and slots.** Quantity comes from the limit and the signal close's equity, not the
  next open's fill. A position that will sell at the next open still occupies one of the 6
  slots, and blocks a new signal for its symbol, when that session's entries are chosen.
- **Breakers.** The paper book judges daily loss and drawdown at the close and the pause
  latches until you resume it (D18); the backtest judges at the open and does not latch.
- **Booking time.** A sale priced at the open or the stop is booked at the close of the
  session whose run saw it. Nothing is a resting order: this is a local simulation.
- **Entry session.** As in the backtest, the stop is not checked on the entry session. A
  broker-held stop would be live then.
- **Missed sessions.** Run every session. After a gap, exits are replayed with the reason
  and price of the first session that would have sold, but booked late; a pending entry
  whose fill session was skipped expires unfilled.
- **Missing bars.** If a held symbol has no bar for the session (halt, delisting), the
  snapshot fetch fails and no position is processed. The backtest only skips that symbol.
- **Splits.** The stop and `exit_level` stay in the signal session's prices. A split while
  a position is open rescales the bars but not the position, so the replay can record a
  false stop or signal exit. Check held symbols for splits before running, and disregard
  that trade's result if one happened.
- **Daily bars.** As in the backtest, a session that touches both the stop and a better
  price is treated as stopped.

## `volatile_swing`: daily cadence and stage switches

`volatile_swing` is **unvalidated**. It was built without the out-of-sample gate
([plan](../volatile-swing-plan.md) amendment A1, Alpaca paper only), and in sample setup A
lost money in every configuration while setup B never reached 100 trades (plan section
5.1). Nothing here is evidence of an edge, and none of it is financial advice.

### Switches per stage

Only you make these, as reviewed edits of `config/strategies.yaml`; the committed values
stay `STAGE_2_HISTORICAL_BACKTEST` and `mode: backtest`.
`strategy_candidate_selection.activation_stage` is global, so raising it also opens the
other strategies' commands for that stage.

| Stage | `activation_stage` | `strategy_controls.volatile_swing.mode` | Run each session |
|---|---|---|---|
| 3: candidate list | `STAGE_3_DAILY_READ_ONLY_CANDIDATE_LIST` | `shadow` | `volatile-swing-candidates` |
| 4: shadow | `STAGE_4_SHADOW_RECOMMENDATION_TRACKING` | `shadow` | `volatile-swing-candidates` |
| 5: local paper book | `STAGE_5_LOCAL_PAPER_BOOK` | `paper` | `volatile-swing-candidates`, then `volatile-swing-paper-cycle` |

A per-strategy `activation_stage` under `strategy_controls.volatile_swing` is optional and
defaults to the global one; it can only be lower.

**Stage 4 has no outcome tracker for this strategy.** Do not run
`strategy-shadow-update` against `data/volatile-swing-paper.sqlite3`: it applies the
generic engine exits (trailing stop, ATR target, no signal exit), and the rows it writes
cannot be removed. The `strategy-shadow-report` evidence in the section below is therefore
not available here; record what you reviewed in the config change that moves the stage.

Stage 5 uses `config/paper_books.volatile_swing.yaml` (the command's default) with
`data/volatile-swing-paper.sqlite3`. To stop new entries, set the mode back to `shadow` or
`backtest`; keep `activation_stage` at stage 5 until the book is flat, so the paper cycle
still exits what is open. The breaker and its resume are described under
[Stage 5 for `volatile_swing`](#stage-5-for-volatile_swing).

### Daily order (D17)

After about 16:30 ET, for the session that just closed:

```bash
DAY=2026-12-04
SNAPSHOT=data/forward/volatile-swing-$DAY.snapshot.json
python -m trading_research.cli volatile-swing-candidates --as-of "$DAY" \
  --assets-csv data/alpaca-assets.csv --earnings-csv data/volatile-swing-earnings.csv \
  --data-source alpaca --snapshot "$SNAPSHOT"
# stage 5 and later (at stages 6-7 it creates the entries the attached `submit` pass sends)
python -m trading_research.cli volatile-swing-paper-cycle --as-of "$DAY" \
  --data-source alpaca --snapshot "$SNAPSHOT"
```

The first command takes at least 35 minutes on a first fetch, and both must finish before
the next session's run. If the paper cycle reports that the snapshot is missing a symbol
(a held name that left the candidate list), give it its own new `--snapshot` path.

### Scheduling (text only; you install and activate it)

Nothing in this repository installs or loads a schedule. If you want one, put the two
commands in a wrapper you review, for example `~/bin/volatile-swing-daily.sh` (it needs
the Alpaca market-data variables in its environment; do not write them into the repository):

```sh
#!/bin/sh
set -eu
cd /ABSOLUTE/PATH/TO/ai_stock_trading_v2
DAY=$(TZ=America/New_York date +%F)
SNAPSHOT=data/forward/volatile-swing-$DAY.snapshot.json
.venv/bin/python -m trading_research.cli volatile-swing-candidates --as-of "$DAY" \
  --assets-csv data/alpaca-assets.csv --earnings-csv data/volatile-swing-earnings.csv \
  --data-source alpaca --snapshot "$SNAPSHOT"
.venv/bin/python -m trading_research.cli volatile-swing-paper-cycle --as-of "$DAY" \
  --data-source alpaca --snapshot "$SNAPSHOT"
```

Drop the last command below stage 5. On a market holiday the first command fails and
nothing runs. Cron, on a machine whose clock is in US Eastern time:

```cron
30 16 * * 1-5 /bin/sh /Users/YOU/bin/volatile-swing-daily.sh >> /Users/YOU/volatile-swing.log 2>&1
```

Or a launchd agent (`~/Library/LaunchAgents/local.volatile-swing-daily.plist`); `Hour`
and `Minute` are local time, and one dictionary is needed per weekday (1 to 5):

```xml
<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0">
<dict>
  <key>Label</key><string>local.volatile-swing-daily</string>
  <key>ProgramArguments</key>
  <array><string>/bin/sh</string><string>/Users/YOU/bin/volatile-swing-daily.sh</string></array>
  <key>StartCalendarInterval</key>
  <array>
    <dict><key>Weekday</key><integer>1</integer><key>Hour</key><integer>16</integer><key>Minute</key><integer>30</integer></dict>
    <!-- repeat for Weekday 2, 3, 4 and 5 -->
  </array>
  <key>StandardOutPath</key><string>/Users/YOU/volatile-swing.log</string>
  <key>StandardErrorPath</key><string>/Users/YOU/volatile-swing.log</string>
</dict>
</plist>
```

## Stages 6 and 7 for `volatile_swing` (Alpaca paper, broker-held stops)

Stage 6 trades the `volatile_swing` book on **Alpaca paper only**, with each position's
stop resting at the broker as a GTC order from the moment the entry fills
([plan](../volatile-swing-plan.md) Step 6B, D17). Stage 7 runs it for the D19 soak. Live
trading is not possible: `allow_live_broker` stays `false` and the runtime client accepts
only a runtime that proves paper mode. The strategy is still **unvalidated** (amendment A1).
**Every step in this section is yours to run.** Claude does not place, cancel or read
paper orders, change stages or activate a schedule.

The order manager is `paper_books/attached_order_manager.py`; it ships disabled
(`external_broker.attached_orders.enabled: false` in `config/paper_books.volatile_swing.yaml`).

How the local book follows the broker once the section is enabled:

- **Fills.** Each broker fill of an entry's orders is recorded for the soak report and, in
  the same write, applied to the local ledger at the broker's price: the entry BUY opens
  the position and settles cash, and every stop, exit or corrective SELL closes it. The
  rest of the entry's cash reservation is released once its BUY can fill no more. A SELL
  the ledger cannot cover (its BUY was never applied) is not recorded; it raises a critical
  `LEDGER_POSITION_MISMATCH` and entries halt. The local drawdown and daily-loss breakers
  value this ledger.
- **Entries.** `volatile-swing-paper-cycle` still turns signals into pending intents, but
  the lifecycle neither fills them nor queues them for the manual flow. The `submit` pass
  sends them as OTO GTC orders before the next open. An intent not submitted by the next
  lifecycle run can no longer be, so it expires and its cash is released.
- **Exits.** The broker's GTC stop owns the stop exit; the lifecycle records the stop
  decision and sells nothing. A signal exit, the 5-session time stop or a manual exit
  request is recorded as an exit decision. The backtest sells a signal exit or time stop at
  the open after the close that decided it, so that close records `SIGNAL_EXIT_PENDING` or
  `TIME_STOP_PENDING`, and the next session's `exits` pass sells at that open. The pass
  turns the newest such decision since the entry's fill into one A4 option 2 exit (cancel
  the stop, confirm, sell, confirm); a later `EXIT_SIGNAL` or `EXIT_MAX_HOLDING_PERIOD`
  still counts if a pass was missed. Each
  decision starts at most one attempt: a failed exit (stop re-placed, critical alert) is
  retried only by the next session's decision.
- **Manual flow.** `external-paper-preview` and `external-paper-submit` refuse this book
  (`ATTACHED_BOOK_MANUAL_ORDER_REFUSED`): a manual DAY order would have no broker stop, or
  would sell shares a resting stop also covers.
- **Code-level kill.** `LOCAL_LEDGER_FILL_BRIDGE_AVAILABLE` in `attached_order_manager.py`
  set to `False` closes the manager's gate for every broker action whatever the
  configuration says.

### 1. The overnight GTC gate (once, before anything else)

Alpaca paper has not yet shown that a GTC stop leg survives a session close
([capability record](../alpaca-capability/README.md), A3). The manager refuses every
broker action until you record that it does. Use a paper account dedicated to this book.
The tool is `scripts/volatile_swing_overnight_gtc_check.py`; it talks to Alpaca paper
through the isolated paper runtime with your `ALPACA_*` paper credentials in the
environment (see [`alpaca-paper-operations.md`](alpaca-paper-operations.md)).

1. **Place** during a regular session (09:30 to 16:00 ET): one share, an OTO GTC limit BUY
   at a marketable limit you choose (at or above the ask) with a GTC stop leg at most half
   the limit. It writes `data/volatile-swing-overnight-gtc-check.json`.

   ```bash
   .venv/bin/python scripts/volatile_swing_overnight_gtc_check.py --operator YOUR_NAME \
     place --symbol SPY --limit-price 600.00 --stop-price 300.00 --confirm-paper-order
   ```

2. **Observe** on any later trading session, after the placement session's close. It
   reads the order and its legs and writes the evidence record (ids, states, time in
   force, timestamps) to `docs/alpaca-capability/overnight-gtc-evidence.json`. The result
   is `SURVIVED` only if the entry filled and the GTC stop leg is still working; otherwise
   `NOT_SURVIVED` with reasons, which the manager refuses. It never overwrites a record.

   ```bash
   .venv/bin/python scripts/volatile_swing_overnight_gtc_check.py --operator YOUR_NAME observe
   ```

3. **Flatten** during a regular session: it cancels an unfilled entry, cancels the stop leg
   and confirms the cancel, then sells the share at market. Outside the session it refuses
   before cancelling anything, so the stop stays. Re-run it until it reports `FLATTENED`.

   ```bash
   .venv/bin/python scripts/volatile_swing_overnight_gtc_check.py --operator YOUR_NAME \
     flatten --confirm-paper-order
   ```

Commit the evidence file in a reviewed change, and only if it says `SURVIVED`, update the
capability record's A3 row. A leftover share or order from the check is a position
mismatch for the book's reconciliation, so flatten before enabling stage 6.

### 2. Enable the attached-order section

Start stage 6 with the book flat: no open position and no pending entry left from stage 5. A
local simulated position has no broker order behind it, so the `exits` pass never sells it
and reconciliation reports it as a `POSITION_MISMATCH` (the ledger holds what the broker
does not), which halts new entries.

In reviewed changes, after the evidence is committed:

- `config/paper_books.volatile_swing.yaml`: `external_broker.enabled: true`,
  `enabled_book_ids: [BASELINE]`, `allow_order_submission: true`, and under
  `attached_orders`: `enabled: true` and
  `overnight_gtc_evidence_path: docs/alpaca-capability/overnight-gtc-evidence.json`.
  Keep `one_share_per_entry: true` until partial-fill leg coverage is shown at Alpaca.
  `execution.allow_live_broker` stays `false`. The manager refuses an entry whose
  one-share notional is above the lower of `external_broker.maximum_order_notional_usd`
  (committed `50.00`) and `risk.max_order_notional_usd`, and it counts every entry toward
  `maximum_daily_notional_usd` (committed `150.00`). At those values any name priced above
  $50 is refused, and a batch stops at its first refusal. Raise them in the same reviewed
  change if you want such names traded. The manual flow's `permitted_order_types` and
  `permitted_time_in_force` lists do not apply to the manager's GTC OTO orders.
- `config/strategies.yaml`: `activation_stage: STAGE_6_SUPERVISED_ALPACA_PAPER` (stage 7:
  `STAGE_7_MULTI_DAY_PAPER_SOAK`) and `strategy_controls.volatile_swing.mode: paper`.

Then verify the account and capture the reconciliation baseline against this book's
database (the gate also checks that the evidence came from this account):

```bash
export RESEARCH_DATABASE_PATH=data/volatile-swing-paper.sqlite3
python -m trading_research.cli external-paper-account-check --book-id BASELINE \
  --paper-books-config config/paper_books.volatile_swing.yaml
python -m trading_research.cli external-paper-activate-baseline --book-id BASELINE \
  --operator YOUR_NAME --paper-books-config config/paper_books.volatile_swing.yaml
```

### 3. Scheduler activation (yours)

The manager also refuses without a current recurring-scheduler activation record in
`data/volatile-swing-paper.sqlite3`. Record it with the two-step activation in
[`recurring-local-paper-trading.md`](recurring-local-paper-trading.md) (with
`RESEARCH_DATABASE_PATH` set as above), and deactivate it the same way. Installing and
loading a cron or launchd job is separate and also yours; see
[Scheduling](#scheduling-text-only-you-install-and-activate-it). The D17 day is: scan after
the close (`volatile-swing-candidates`, `volatile-swing-paper-cycle`), submit the next
session's OTO entries before 09:30 ET, then during the session run the exit pass, the
management pass (validity-window cancels, stop coverage after each fill, exits in progress,
GTC stop refreshes) and the reconciliation pass. Each pass talks to Alpaca paper through the
isolated paper runtime with your `ALPACA_*` paper credentials, checks the manager's gate
before starting the runtime, and needs `--confirm-paper-orders`:

```bash
export RESEARCH_DATABASE_PATH=data/volatile-swing-paper.sqlite3
# before 09:30 ET: the OTO GTC entries for today's session
python -m trading_research.cli volatile-swing-attached submit --operator YOUR_NAME --confirm-paper-orders
# after 09:30 ET: exits from last night's decisions, then management and reconciliation
python -m trading_research.cli volatile-swing-attached exits --operator YOUR_NAME --confirm-paper-orders
python -m trading_research.cli volatile-swing-attached manage --operator YOUR_NAME --confirm-paper-orders
python -m trading_research.cli volatile-swing-attached reconcile --operator YOUR_NAME --confirm-paper-orders
```

Run `manage` again during the session (for example every 15 minutes) so stop coverage is
checked soon after each fill and an exit SELL left unfilled past
`exit_fill_timeout_seconds` is cancelled and its stop re-placed. Run `reconcile` at least
once after the close. Every pass prints JSON and exits 2 on a refusal or error.

### 4. Reconciliation, kill switch and breaker

- **Reconciliation** (`reconcile_attached_orders`) reads each stop leg through its parent
  and checks that every held share is covered by a working stop, that each symbol's broker
  position equals what the tracked entries hold, and that no order is left working for an
  entry that holds nothing. Such an orphan is cancelled only once the position is closed
  and the symbol reconciles. Each mismatch is a critical reconciliation
  (`STOP_COVERAGE_GAP`, `POSITION_MISMATCH`, `ORPHAN_ORDER_OPEN`, ...) that halts new
  entries until a later pass finds that scope consistent. It also records every broker fill
  for the soak report. Critical alerts (failed exits, stop re-placement) still need
  `shadow-alert-resolve` after you have checked the account.
- **Exit outcome unknown** (`EXIT_OUTCOME_UNKNOWN`). If an exit SELL's submission times out and
  the broker does not show it, the manager does not re-place the stop, because the SELL may be
  live and a stop beside it would compete for the same shares. It looks the SELL up on every
  pass. Only if the SELL is still not visible after `exit_fill_timeout_seconds` from its
  submission does it treat the order as never placed, close the attempt and re-place the stop.
  Before re-placing a stop it always cancels, and confirms the cancel of, any exit SELL that is
  still working. An exit of a partly filled entry first cancels and confirms the entry's
  remaining BUY, while the stop still rests.
- **Fill time unrecoverable** (`FILL_TIME_UNRECOVERABLE`). Fill times come from the broker's
  `filled_at`, from a still-working order's last update, or from the end time of an order that
  was submitted and ended on the same market date. A partial fill on an order that ended on a
  later session without `filled_at` cannot be dated, so it is not recorded and entries halt.
  Check the account's fill activity and resolve it by hand before resuming.
- **Kill switch.** Set it with `shadow-kill` with `RESEARCH_DATABASE_PATH` pointing at this
  book's database. It blocks new entries only; it never cancels a resting stop, so open
  positions stay protected. To close a position yourself, use the manager's
  `OPERATOR_EXIT` (cancel the stop, confirm, sell, confirm). At stages 6 and 7, stop new
  entries with the kill switch, not by setting the mode back to `shadow`, lowering the
  stage or deactivating the scheduler: any of those closes the manager's gate, which then
  also refuses its management, exit and reconciliation passes. Resting stops stay at the
  broker, but exits, coverage checks and GTC stop refreshes stop until the gate reopens.
- **Breaker.** The 3% daily-loss and 10% drawdown pauses block new entries only; stops and
  exits keep working. Resume as in [Stage 5 for `volatile_swing`](#stage-5-for-volatile_swing).

### 5. Stage 7 soak and the D19 exit

Run the read-only soak report whenever you review the soak. It reads the book's database
read-only and the daily-bar snapshots already on disk for session opens (pass every
snapshot covering a fill session); no network, broker or credentials. The snapshots must
be unadjusted (`raw`): split- or dividend-adjusted opens are rescaled by later corporate
actions and are refused.

```bash
python scripts/volatile_swing_soak_report.py --db data/volatile-swing-paper.sqlite3 \
  --bars-snapshot data/forward/volatile-swing-2027-03-31.snapshot.json \
  --output data/forward/volatile-swing-soak-report.json
```

It reports the calendar span, closed round trips, each fill's slippage against the price
the backtest would have used (entry: the limit, or a lower open; stop: the stop, or the
open when it gapped below; signal and time exits: the session open), and expectancy. D19
passes (exit status 0) only when all five hold: at least 3 calendar months from the first
entry fill to the last fill, at least 30 closed round trips, mean slippage within 10 bps
for entries and exits and within 20 bps (2x) for stops with every fill priced,
expectancy of at least $0 per round trip, and no `FILL_TIME_UNRECOVERABLE` fill (a broker
fill the manager could not date is missing from the fills table, so trips and P&L are
incomplete; resolving the alert does not restore it). Exit status 1 is a D19 fail and 2 an input error.
Corrective sells are listed but not measured. A pass is evidence about paper execution and
costs only, not about an edge; record it in the plan and stop or continue the soak by a
reviewed change.

## Evidence for moving up a stage

Stage 4 to 5: at least 20 evaluated sessions and 15 eligible signals per strategy,
and no metric `BELOW` its band. Stage 5 to 6: at least 20 market days with clean
reconciliation every day, no unexplained breaker pause, paper fills that agree with
the shadow outcomes for the same signals, and metrics within the bands. Record the
evidence in the config change that moves the stage.

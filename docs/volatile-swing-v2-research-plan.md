# Volatile Swing v2 — Selection-Logic Research Plan

**Status:** Accepted (2026-12-03). Decisions V1–V9 adopt the recommendations
(section 3). Ready for implementation with the `implement-large-feature`
runner (section 9).
**Implementation status (2026-12-13):** the R0–R6 software is done; every operator run is pending
([runbook](runbooks/strategy-backtesting.md)), so there is no research result yet.
**Stage:** Research only. Every new candidate starts at `mode: backtest`.
**Source:** An external research review dated 2026-12-03 (not committed). It
ranks five candidate strategy families and asks for data repair and stricter
validation before more tuning. This plan checks that review against the code
and turns the parts that hold into build steps.
**Relationship to the v1 plan:** [`volatile-swing-plan.md`](volatile-swing-plan.md)
stays authoritative for `volatile_swing` v1 and its Step 6 paper wiring
(Amendment A1). This plan does not change v1, its paper book, or its
out-of-sample ledger. Nothing here is financial advice.

## 1. Goal

v1 Setup A lost money in all six in-sample configurations, and Setup B traded
too rarely to judge (v1 plan, section 5.1). Before tuning more indicators,
answer two questions with evidence:

1. **Is the v1 result caused by how the backtest measures it?** Check the data,
   the funnel and the execution model.
2. **Does a different selection rule add value beyond market exposure?** Test
   two tightly specified daily-bar candidates against matched random entries.

The 2024-onward holdout has not been used. It stays unused until the selection
procedure and acceptance gate in section 7 are frozen.

## 2. Review check: what holds and what the code changes

| Review claim | What the code shows | Consequence |
|---|---|---|
| Daily entries fill at the next open | No. Entry is a day limit at the signal close (D13), filled at `min(open, limit)` (`backtesting/engine.py`, entry loop). A gap-up rebound never fills | **New finding:** the entry order may select against the trades a dip-buyer most wants. Diagnose it in R1 before building candidates |
| Entry slippage is 10 bps | When open ≥ limit, the fill is clamped to the limit, so that entry pays **0 bps** | Costs are understated on part of the fills. Fix this in R3 |
| A permanent 10% halt may explain few trades | The backtest breaker re-reads drawdown every session and **does not latch** (engine comment). The paper book (D18) latches until the operator resumes it | Backtest and paper differ. Add an opt-in latching mode for parity, and report the breach sessions (already in `drawdown_breach_sessions`) |
| Missing earnings coverage must not count as "no earnings" | Already done: `earnings_not_covered` is a separate reject reason | No change. The repair is coverage itself (R2) |
| Actual earnings dates add hindsight | True. `data/volatile-swing-earnings.csv` holds SEC 8-K Item 2.02 filing dates, which are actual dates, not dates scheduled at the time | Label the guard an approximation and test sensitivity (R2) |
| 866 of 869 delisted names removed | True. They have no SEC ticker mapping, so the earnings guard drops them | The sample leans to survivors. Repair it in R2 |
| Log counts at each funnel stage | Universe reason codes exist (`volatile_universe.py`). Nothing counts them by stage, year, or active versus delisted | Build the funnel report (R1) |
| Sector-relative reversal needs sector data | The backtest path has no sector source; the asset CSV has none | New data input (R5). The only free option is SEC SIC codes, which are current, not historical |
| Apply the $10 floor to contemporaneous prices | The sweep and holdout fetch **split-adjusted** bars (`volatile_swing_step7.py`, `adjustment="split"`). A stock that later split forward shows a lower historical price, so a later split can change whether a past session was eligible | **Confirmed look-ahead in eligibility.** R2 adds a raw-price basis for the price floor |
| The universe is D7: price ≥ $10, liquid, top 20% ATR% | Not only D7. The scanner also applies `config/screening.yaml` through `classify_safety_status`, which rejects price above **$25** and 20-day daily-return volatility above **8%** (`backtesting/screening_profile.py`). The v1 "most volatile" universe was really $10–$25 stocks with volatility capped at 8% | **New finding.** v1 tested a narrower and less volatile universe than D7 describes. V9 gives v2 its own screening profile; the funnel counts this stage |
| Six positions, 10% cap, 0.75% risk limit exposure | Matches D12. At ATR/price above 2.5% the risk budget binds before the 10% cap | Report exposure and return on invested capital (R3). Sizing stays as it is |

## 3. Decisions

Settled with the operator on 2026-12-03 (the recommendations, adopted as
written).

| # | Decision | Choice |
|---|---|---|
| V1 | Entry order for v2 candidates | Add an opt-in `next_open` market entry to the engine. Run each v2 candidate under **both** conventions, as two pre-registered variants. Paper stays on the v1 limit until the comparison is done |
| V2 | Sector source for candidate 2 | SEC submissions SIC code, grouped at the 2-digit major group. Label it "current classification applied historically" |
| V3 | Delisted earnings coverage | Map delisted names to an SEC CIK by matching the asset-CSV name against SEC's entity-name index (`cik-lookup-data.txt`, which includes former filers), with a match-quality check. Only exact normalized-name matches with one CIK are accepted. Names still unmapped stay excluded, and every report shows the imbalance |
| V4 | v1 Step 6 paper | Keep it running as an **operational** test only (fills, stops, reconciliation). Do not promote Setup A beyond its current stage on the strength of v2 work |
| V5 | Scope | Build candidates 1 and 2 only. Candidate 3 waits for the R1 funnel. Candidates 4 (intraday opening range) and 5 (monthly momentum) go to the backlog as separate families |
| V6 | Who runs what | Unchanged from v1 D23: the operator runs every credentialed fetch and sweep. Claude writes code, tests and commands |
| V7 | Price floor basis | The $10 floor reads raw (unadjusted) closes from a second, operator-fetched raw snapshot. Indicators, ATR and fills keep the split-adjusted series. v1 results are not recomputed unless the flag is set |
| V8 | Strategy identities | New ids `trend_pullback` (C1) and `sector_reversal` (C2), backtest-only, separate from `volatile_swing`. They reuse its screen, sizing and exits |
| V9 | Screening profile | v2 candidates use a dedicated profile, `config/screening.volatile_swing_v2.yaml`, matching D7: no $25 price cap and no realized-volatility cap; the other screening gates stay. The v1 negative control runs under both the v1 profile and the v2 profile, so the effect of the caps is measured. `config/screening.yaml` is unchanged |

## 4. Candidates (pre-registered, one fixed version each)

Shared rules, carried over from v1: the D7 liquidity screen (US common stock,
close ≥ $10, 20-session average dollar volume ≥ $25M); long only; the earnings
guard; a fixed 3×ATR(14) stop with no trailing stop and no target; a forced
exit after 5 sessions; 0.75% risk; at most 6 positions and 10% of equity per
stock; the 10% drawdown breaker. Each candidate runs **with** and **without**
the top-20% ATR screen and under both entry conventions (V1): four variants,
fixed before any result is seen.

### C1 — Trend-filtered pullback

- Entry: RSI(2) < 10, close > SMA(200), SMA(50) > SMA(200). RSI branch only;
  no Bollinger branch and no market filter.
- Exit: after a close above SMA(5), sell at the next open, even below entry.
- Control: random entries drawn from the **same trend-qualified** stock-sessions
  at the same rate (a new eligibility predicate for the existing random-entry
  baseline).

### C2 — Sector-relative reversal

- Signal: 5-session return minus the median 5-session return of same-sector
  peers, excluding the stock. Peers come from the **liquidity-eligible**
  universe, not the ATR-screened one; with the ATR screen, almost no sector
  would have 10 peers. Skip the sector when it has fewer than 10 peers.
- Entry: bottom decile of the relative return, own 5-session return < 0,
  close > SMA(200). Fill slots from the weakest relative return, with symbol as
  the tie-break.
- Exit: the rolling 5-session relative return turns non-negative, then sell at
  the next open; or the shared stop or timeout.
- Controls: matched random entries, plus a raw 5-day-loser rule with the same
  execution.

### Negative control

v1 `A_rsi15_sma5`, rerun under every R1–R3 change, so the effect of the
measurement fixes is visible apart from any new candidate. It runs under both
entry orders (V1) and both screening profiles (V9): four control variants.
With the eight candidate variants, exactly 12 variants are pre-registered.

### Deferred

- **C3, failed-breakdown range reclaim** (ADX(14) < 20, low below L, close back
  above L and below the midpoint). Build only if the R1 funnel shows that
  setup-B-style signals are rare in the market, not removed by the filters.
- **C4, opening-range breakout with relative volume.** A separate intraday
  family that would build on `intraday_engine.py`. First prerequisite: an audit
  of historical intraday bars and quote coverage.
- **C5, 12-1 month momentum.** Needs a 20-session holding period, which is a
  change of mandate. A separate plan if wanted.

## 5. Build steps

Each step is one PR, written test-first, and passes `nox -s ci`. Engine
changes also pass `nox -s safety_typecheck`, and existing strategies'
results stay byte-identical (`tests/unit/test_backtest_engine_golden.py`).

### R0 — Pre-registration and trial ledger

- A committed, append-only research-trial ledger
  (`data/research/volatile-swing-v2-trials.jsonl`): every variant run,
  including abandoned ones, with its config hash, data hashes, window and
  result digest. The sweep refuses to run a variant that is not in the
  pre-registered list in section 4.
- Freeze this plan's section 4 and section 7 in the same commit.

### R1 — Funnel and diagnostics on v1 (no new strategy)

- Funnel counts per stage, split by year and by active versus delisted:
  listings → common stock → price/liquidity → history → ATR rank → setup signal
  → earnings (blocked / uncovered / clear) → capacity → drawdown/daily-loss →
  limit fill → exit.
- Trade diagnostics: maximum adverse and favourable excursion in ATR units,
  exit-reason attribution, `LIMIT_NOT_FILLED` rate, and drawdown breach
  sessions with the positions open at the time.
- Entry-order diagnostic: v1 Setup A and B under limit-at-close versus
  next-open (needs the R3 engine option; R1 adds the report column).
- Output: a funnel section in the report, and a short written finding in this
  plan. Decides V5's candidate 3 question.

### R2 — Data repair

- Delisted CIK mapping (V3), extending `volatile_swing_earnings.py`, with a
  match report. Re-measure coverage by active/delisted status.
- Label earnings dates `actual` (approximation) in reports. Add a
  sensitivity run that widens the guard window by ±2 sessions. An unguarded
  run is a diagnostic only and is never a candidate.
- Price floor on raw closes (V7): the fetch tooling gains a raw-adjustment
  snapshot (operator-run), and the universe screen takes an optional raw-close
  map for the price check only. Reports state which basis was used.
- SIC codes for C2 (V2) are captured in the same SEC pass, since the
  submissions document already carries them.
- Held positions with no later bar (delisted) are already counted
  (`missing_position_bar_count`). Make a non-zero count fail the report, not
  just warn.

### R3 — Engine and report options (all opt-in)

- `entry_order: next_open`: a market fill at the next open plus slippage. The
  entry is admitted and sized on the book as it stood at the open, so a slot,
  cash or equity freed by an exit later that session cannot be used. The new
  position then holds the rest of its entry bar, so its stop, partial profit
  and target can trigger that session (PR 49 review). It is admitted before
  that session's limit entries, but every higher-ranked limit entry for a
  symbol not held at the open counts as a taken slot, filled or not, so the
  combined book's slot order holds across entry orders. In a run with
  `next_open` entries, a scheduled exit (a pending signal exit or the time
  exit) sells at the open before an intraday stop is considered, and the
  `drawdown_latch` also trips on a breach at the open. Such a breach is also
  recorded in `drawdown_breach_sessions` when a later intraday exit repaired it.
  An open that gaps down far enough for the engine's ATR stop to reach zero
  keeps the strategy's stop when it is below the fill, and is otherwise rejected
  as `INVALID_ATR_RISK_LEVELS` instead of stopping the run (the 2026-12-16 sweep
  failed on this).
  The default stays the limit.
- Fix entry slippage on clamped limit fills so every entry pays the configured
  slippage. This changes v1 results, so it is opt-in under a new flag and the
  v1 golden stays pinned.
- `drawdown_latch: true` for parity with paper D18 (default off).
- Report: average exposure, time in market, turnover, return on invested
  capital, per-year trades and results, concentration by stock, sector and
  year, and block-bootstrap 90% intervals for expectancy and Sharpe
  (20-session blocks).
- Cost stress: base 10 bps per side and 20 bps on stop exits; stress 20 / 40.

### R4 — C1 trend-filtered pullback

- Scanner in `strategies/` (no model imports), config at `mode: backtest`,
  the four variants from section 4, and the trend-qualified random-entry
  control.
- The operator runs the in-sample sweep. Results are recorded in section 6.

### R5 — Sector data and C2 sector-relative reversal

- An operator-run fetch of SIC codes into a versioned CSV (symbol, cik, sic,
  captured_at), loaded like the asset CSV. Symbols without a SIC are excluded
  and counted.
- Scanner, config, four variants, and the two controls.
- The operator runs the in-sample sweep. Results are recorded in section 6.

### R6 — Freeze and single holdout

- Reuse the v1 freeze and run-once ledger tooling behind a strategy key.
- Freeze code commit, data hashes, the surviving variant per candidate and the
  section 7 gate before opening 2024-01-01 onward. One run per frozen variant.
  A failure is recorded as a failure; retuning on 2024 onward is not allowed.
- If more than one candidate survives, evaluate them as **one** combined book
  under a single 6-position limit and risk budget.

### R7 — Paper (only after R6 passes)

A separate amendment to the v1 Step 6 book, or a new book, following v1 Step 6
and D19. A cost-adjusted shadow ledger runs alongside broker P&L. Paper must
use the paper endpoint only and fail closed otherwise.

## 6. Results

| Step | Date | Variant | Trades | Expectancy | Sharpe | Max DD | Random p95 Sharpe | Note |
|---|---|---|---|---|---|---|---|---|

## 7. Acceptance gate

Development (2018–2023, already inspected; robustness evidence, not proof):

- At least 100 completed trades.
- Positive net expectancy overall, and in at least two of 2021, 2022 and 2023.
- Positive expectancy under the stressed costs (20 / 40 bps).
- Sharpe above the 95th percentile of the matched random-entry control.
- No single stock contributes more than 20% of net profit.
- Maximum drawdown ≤ 20%. Zero stale-marked positions.

Holdout (2024 onward, once per frozen variant): the v1 plan's section 6 gate
(≥ 100 trades, positive expectancy after costs, Sharpe above SPY and above the
random p95, max drawdown ≤ 20%, no stale marks).

## 8. Risks

| Risk | Mitigation |
|---|---|
| Many variants find a lucky winner | Pre-registered variants, trial ledger, no grid over screen × entry × exit × hold, a single holdout |
| The trend filter is just market beta | Random-entry control drawn from the same trend-qualified set |
| Current SIC codes applied historically | Labelled caveat. C2 conclusions are limited to that approximation |
| Survivorship remains after repair | Coverage by status in every report; conclusions limited to the covered sample |
| `next_open` and limit results disagree | Both are pre-registered variants. Paper switches only after the holdout |
| Concurrent v1 Step 6 work | v2 adds new modules and opt-in engine flags only. It does not edit the v1 paper book |

## 9. Implementation

The software part of R0–R6 runs as one `implement-large-feature` run. The
manifest is at `.feature-runs/volatile-swing-v2/manifest.json` (local, not
committed). Its tasks, in dependency order:

| Task | Covers | Main output |
|---|---|---|
| `01-trials` | R0 | Pre-registered variant registry and append-only trial ledger |
| `02-engine` | R3 engine | Opt-in `entry_order`, `entry_slippage_on_clamped_limit`, `drawdown_latch`; v1 golden unchanged |
| `03-report` | R1, R3 report, section 7 development gate | Funnel counts, excursions, exposure, per-year slices, cost stress, block bootstrap |
| `04-data` | R2, V9 | Delisted CIK mapping, SIC capture, raw-price floor, v2 screening profile |
| `05-trend-pullback` | R4 | `trend_pullback` scanner, config, trend-qualified random control |
| `06-sector-reversal` | R5 | Sector CSV loader, `sector_reversal` scanner, controls |
| `07-sweep-freeze` | R4–R6 tooling | v2 sweep, freeze and run-once holdout behind strategy keys; runbook |
| `08-review` | All | Integrated review and `nox -s ci` |

The R3 engine work comes before the R1 diagnostics, because the entry-order
diagnostic needs the `next_open` option.

**Preconditions for launch.** The v1 Step 6 run
(`.feature-runs/volatile-swing-step6`) has finished and its changes are
committed. The v2 run starts on its own branch, `volatile-swing-v2`, cut from
that commit, with a clean tree.

**What the run does not do.** It fetches no data, runs no sweep, opens no
holdout, makes no broker or model call, and commits nothing. After it
finishes, the operator runs the commands in the runbook section that
`07-sweep-freeze` writes, records results in section 6, and decides on C3.

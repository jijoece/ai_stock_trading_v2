# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `e0cbc2f4391a2345e2e64e91852a2023f5f00135`
- Subject: Record review fix for corrective SELL retries in REVIEW_FINDINGS.md
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c,2065cff7e9d3bfe7b81b8b948616c81ee1db57e9,3ef474a3658d11e76713fe1eda5d8355381d740c,167ac4d5caf4c2de1330b89be3ae8b71af99c707,a8fc946a6f27feb3719de8c26457e30e92e5256c,dbc0aa297a1b315bbbcb2c50a6ea38ce621b590d,6b333456d1b5d905b0fa57c05a2b5c0c4968c05b,2461e95a8d2fa0132a627be22c47d3222909656d,1dbaeac91eb9767985e2c140ee8827b2e0362d30,acc0bb85c79bc6fad721fa9a75195b0ef29ad4d7,e99f87dda72b2b5ff0929f41952303494befbeee,e0cbc2f4391a2345e2e64e91852a2023f5f00135
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: c80723f980ca44028e73d35d0cbbbda58bad34c0

## Findings

### [P1] Investigate: split-adjusted history contaminates the point-in-time universe screen

Commit: `269b4ba7a6caaf12f782b48a8b1001454b54918f`

Location: `src/trading_research/backtesting/volatile_swing_step7.py:382-384,793-796`; `src/trading_research/backtesting/volatile_universe.py:220-229`

Concern: Verify whether the strategy’s `$10` price and dollar-volume rules are intended to use contemporaneous raw prices. The Step 5/7 snapshot acquisition hard-codes `adjustment="split"`, while the universe screen applies those thresholds directly to the adjusted bars.

Evidence: A split occurring after a historical session changes that session’s adjusted close. The screen then evaluates `last.close < min_price` and `close * volume` using a future-derived adjustment factor. No regression test compares raw versus split-adjusted eligibility.

Potential impact if confirmed: Historical symbols can be admitted or excluded based on a corporate action that was unknown on the simulated date, changing the universe, signals, tuning results, and OOS acceptance evidence.

Investigation and conditional remediation: Verify the price-adjustment contract against the strategy specification and a split example first. Only if confirmed, use a point-in-time-appropriate raw-price basis for the price/liquidity gates, preserve adjusted data where needed for return calculations, and add regression coverage proving a later split cannot alter earlier screen eligibility. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Inspected the complete chronological commit range, current screen and snapshot paths, and related runbooks. `git blame` attributes the hard-coded Step 5/7 snapshot choices to `269b4ba`. Targeted pytest collection was blocked because the sandbox has no usable temporary directory.

Resolution (fix commit `c80723f`): Confirmed. Plan section 4.1 sets "Close ≥ $10" and a 20-session close × volume floor for each session. Every Step 5/7 and report path fed only `adjustment="split"` bars to `_screen_prepared`, so a later split rescaled earlier closes. A later 1:10 reverse split, for example, admits a stock that traded at $2. Fix:

- `screen_universe` and `screen_session` take an optional `price_bars_by_symbol` (unadjusted). The price and dollar-volume rules read only those bars, and a missing unadjusted bar for the session excludes the symbol with `no_bar`. History, ATR ranking, signals and returns keep the split-adjusted bars.
- `volatile_swing_step7 fetch` also writes the unadjusted companion `<name>.raw.json`, and refuses if either file already exists.
- `sweep` and `oos` refuse with `SNAPSHOT_MISSING` when the alpaca companion is missing, and never fetch it.
- The frozen bindings add `price_snapshot_hash`, and `oos` refuses a mismatch.
- `run_volatile_swing_report` screens on the companion and records its hash.
- The daily candidates keep using adjusted bars. Their bars are adjusted only up to the session being screened, so the screened close is the traded one.
- No frozen file was committed yet, so the binding change invalidates no frozen run.
- Runbook `docs/runbooks/strategy-backtesting.md` updated.

Regression tests:

- `tests/unit/test_volatile_universe.py`:
  - `test_a_later_reverse_split_cannot_admit_a_stock_that_traded_below_the_price_floor`
  - `test_a_later_forward_split_cannot_exclude_a_stock_that_traded_above_the_price_floor`
  - `test_screen_with_unadjusted_price_bars_is_invariant_to_a_later_split[10|0.1|3]`
  - `test_a_missing_unadjusted_bar_excludes_fail_closed`
- `tests/unit/test_volatile_swing_step7.py`:
  - `test_sweep_binds_the_unadjusted_price_snapshot_the_universe_screen_reads`
  - `test_sweep_never_fetches_a_missing_unadjusted_companion`
  - the frozen-file validation and OOS binding-mismatch cases for `price_snapshot_hash`
- `tests/unit/test_volatile_swing_fetch_feed.py`:
  - `test_fetch_writes_the_split_snapshot_and_its_unadjusted_companion`
  - `test_fetch_refuses_when_the_unadjusted_companion_already_exists`
  - `test_the_report_reads_the_unadjusted_companion_for_the_universe_screen`

### [P1] Investigate: corrective SELL retries violate the ADR’s once-per-incident boundary

Commit: `e99f87dda72b2b5ff0929f41952303494befbeee`

Location: `src/trading_research/paper_books/attached_order_manager.py:1242-1275`

Concern: Verify whether allowing up to three corrective SELL attempts is authorized by the current safety policy. ADR 0010 A5 specifies that an automatic corrective exit may execute “once per incident”; the final code creates ordinals 1, 2, and 3 after prior attempts terminate.

Evidence: `_corrective_sell()` explicitly retries ended corrective orders and only stops after `_MAX_CORRECTIVE_ATTEMPTS = 3`. The ADR remains unchanged and still states the once-per-incident rule at `docs/adr/0010-automated-live-trading.md:201-204`.

Potential impact if confirmed: A broker-side rejection, delayed state update, or reconciliation race could cause multiple automatic market SELL submissions during one protection incident, expanding broker side effects beyond the approved safety boundary.

Investigation and conditional remediation: Verify the intended policy against ADR 0010 and broker transition guarantees first. Only if confirmed, either enforce one automatic corrective attempt followed by operator escalation or formally amend the ADR with explicit retry, idempotency, and oversell protections, then add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Inspected the final corrective retry implementation, transition table, regression-test additions, and ADR/runbook language. No broker, credentialed test, scheduler, model, or order operation was invoked. Targeted pytest collection was blocked by the unavailable temporary directory.

Resolution (fix commit `c80723f`): Confirmed. ADR 0010 A5 still says "once per incident", and nothing amends it. The conservative branch was taken, and the ADR was not widened:

- `_MAX_CORRECTIVE_ATTEMPTS = 1`.
- An existing corrective is only looked up, never resubmitted. A corrective with an unknown outcome stays the working one.
- Once the single corrective ends with shares still uncovered (rejected, or expired or cancelled after a partial fill), no further SELL goes out. The coverage-gap incident stays open with `corrective_attempts_exhausted` and "operator action required", and new entries stay halted.
- The `PARTIALLY_FILLED -> EXPIRED` transition from `e99f87d` is kept, so an expired partial corrective is still recorded as ended.
- Raising the bound requires an ADR amendment, which the constant's comment and the test both state.

Regression tests in `tests/unit/test_attached_order_manager.py`:

- `test_rejected_corrective_sell_is_not_retried_and_escalates[at_submission|after_acceptance]`
- `test_partly_filled_corrective_that_expires_is_not_followed_by_another`
- `test_corrective_attempts_are_once_per_incident` (pins the bound to 1)

Fix validation: the focused tests passed (428 passed across the attached-order, external-broker and volatile_swing universe/step 7/fetch/early-end/baselines/candidates modules). `nox -s ci` succeeded:

- `tests`: 5093 passed, 213 skipped
- `paper_tests`: 267 passed
- `safety_typecheck`: 0 errors
- `migration_smoke`: OK

Tests or diagnostics run:

- Inspected all 20 requested commits chronologically and their cumulative final diff.
- Reviewed surrounding source, tests, configuration, ADRs, and current runbooks.
- Ran `git diff --check`; it reported pre-existing trailing whitespace in `data/alpaca-assets.csv`.
- Attempted targeted pytest collection; blocked because no usable temporary directory exists.
- No files were modified.

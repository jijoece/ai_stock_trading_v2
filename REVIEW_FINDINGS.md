# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `b45f10fc6e99eb2b7a28b0b2db099b0a47ef8b65`
- Subject: Record review fixes for split-adjusted screen and corrective SELL bound in REVIEW_FINDINGS.md
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c,2065cff7e9d3bfe7b81b8b948616c81ee1db57e9,3ef474a3658d11e76713fe1eda5d8355381d740c,167ac4d5caf4c2de1330b89be3ae8b71af99c707,a8fc946a6f27feb3719de8c26457e30e92e5256c,dbc0aa297a1b315bbbcb2c50a6ea38ce621b590d,6b333456d1b5d905b0fa57c05a2b5c0c4968c05b,2461e95a8d2fa0132a627be22c47d3222909656d,1dbaeac91eb9767985e2c140ee8827b2e0362d30,acc0bb85c79bc6fad721fa9a75195b0ef29ad4d7,e99f87dda72b2b5ff0929f41952303494befbeee,e0cbc2f4391a2345e2e64e91852a2023f5f00135,c80723f980ca44028e73d35d0cbbbda58bad34c0,b45f10fc6e99eb2b7a28b0b2db099b0a47ef8b65
- Review scope: INCREMENTAL
- Fix round: 2
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: 9492c9032fbe4ba909a2414045df609f4d159f94

## Findings

### [P1] Investigate: daily candidate screening uses split-adjusted prices for point-in-time eligibility

Commit: 6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c

Location: src/trading_research/forward_testing/volatile_swing_candidates.py:172-183

Concern: Verify whether daily candidate screening must apply the strategy’s $10 price and dollar-volume rules to contemporaneous traded prices. The command fetches only a split-adjusted snapshot, then passes those bars directly to `screen_universe`.

Evidence: The later c80723f commit added an unadjusted companion snapshot for the Step 7 sweep and report paths, but the daily candidate path still calls `acquire_snapshot(... adjustment="split")` and `screen_universe(... stock_bars)` without `price_bars_by_symbol`. A later split can therefore rescale historical closes and volumes used for the current 220-session screen.

Potential impact if confirmed: Daily signals may include or exclude symbols based on corporate actions known only after historical sessions, breaking point-in-time eligibility and parity with the corrected backtest screen. This can alter liquidity ranking, candidate selection, and downstream paper-trading decisions.

Investigation and conditional remediation: Verify the Alpaca adjustment semantics and the strategy’s price-basis contract against a concrete split example first. If confirmed, fetch or require a raw-price companion for the daily candidate path, use it for price and dollar-volume gates while retaining adjusted bars for indicators where appropriate, and add regression coverage proving later splits cannot change candidate eligibility. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Inspected all 22 requested commits chronologically, the final candidate, universe, backtest, paper-order, configuration, ADR, and runbook paths, and existing split-regression tests. No credentialed tests, broker operations, schedulers, orders, or application models were run.

Tests or diagnostics run: `git log` and commit-stat inspection; cumulative `git diff`; `git blame`; targeted source/test searches; `git diff --check` (reports trailing whitespace in the committed asset CSV). Offline pytest/Nox validation was not run in the read-only sandbox.

Resolution (fix commit `9492c90`): Confirmed. `run_volatile_swing_candidates` accepts any closed past `--as-of` and fetches when it runs. Alpaca's split adjustment applies every split known at fetch time, so a split after `as_of` rescaled that session's close in the only snapshot the screen read. For example, after a 1:10 reverse split, a stock that traded at $2 reads $20 and passes the `$10` rule. The `c80723f` "Price basis" note said the daily path was adjusted only up to its own session, which is not true. Fix:

- The candidate command now also acquires the unadjusted companion `<name>.raw.json` beside `--snapshot`, the same naming and `PRICE_BASIS_ADJUSTMENT` as Step 7 and the report. It passes the companion's bars to `screen_universe(price_bars_by_symbol=...)` for the price and dollar-volume rules. History, ATR, signals, the evaluation input hash and records keep the split-adjusted snapshot.
- The output `data` block reports `screen_price_snapshot_hash` and `screen_price_adjustment`. A rerun reads both files offline.
- The `volatile_universe` "Price basis" docstring, the candidate module docstring and `docs/runbooks/strategy-paper-testing.md` were corrected. The runbook now says the command fetches twice and gives the doubled runtime.
- Regression test `test_a_split_after_the_session_cannot_change_its_eligibility`: AAA trades near $2 through the session and reverse-splits 1:10 afterwards. The candidate run excludes it with `price_below_minimum` and records only BBB, while a control screen on the adjusted bars alone admits AAA. The fetch test now also asserts the companion file, the two SIP fetches and the offline rerun.

Validation: `nox -s tests -- tests/unit/test_volatile_swing_candidates.py tests/unit/test_volatile_universe.py tests/unit/test_volatile_swing_paper_cycle.py` passed (133). `nox -s ci` passed: tests 5094 passed and 213 skipped, paper_tests 267 passed, safety_typecheck 0 errors, migration_smoke OK. `scripts/check_links.sh` reported 0 errors. No credentialed tests, broker operations, schedulers, orders or model calls were run.

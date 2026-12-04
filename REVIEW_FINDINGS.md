# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `a641f102c629286eddb91c7cc198120c5dcfff33`
- Subject: Wait out pending cancels before exiting; fail D19 on adjusted opens or lost fills (PR 47 review)
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c,2065cff7e9d3bfe7b81b8b948616c81ee1db57e9,3ef474a3658d11e76713fe1eda5d8355381d740c,167ac4d5caf4c2de1330b89be3ae8b71af99c707,a8fc946a6f27feb3719de8c26457e30e92e5256c,dbc0aa297a1b315bbbcb2c50a6ea38ce621b590d,6b333456d1b5d905b0fa57c05a2b5c0c4968c05b,2461e95a8d2fa0132a627be22c47d3222909656d,1dbaeac91eb9767985e2c140ee8827b2e0362d30,acc0bb85c79bc6fad721fa9a75195b0ef29ad4d7,e99f87dda72b2b5ff0929f41952303494befbeee,e0cbc2f4391a2345e2e64e91852a2023f5f00135,c80723f980ca44028e73d35d0cbbbda58bad34c0,b45f10fc6e99eb2b7a28b0b2db099b0a47ef8b65,9492c9032fbe4ba909a2414045df609f4d159f94,00b226fc41f26499d4233846f82eca7269c2216e,a641f102c629286eddb91c7cc198120c5dcfff33
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: c0d57c1b33111aea353c9eb5ad8786425f05fc85

## Findings

### [P1] Investigate: corrective SELL can race a pending-cancel stop and oversell

Commit: `6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c`

Location: `src/trading_research/paper_books/attached_order_manager.py:1236-1248`

Concern: Verify whether the coverage-gap path can submit a corrective SELL while a stop is still `pending_cancel`.

Evidence: `_LIVE` includes `pending_cancel`, but such orders are excluded from `view.stops`. The coverage path therefore sees zero coverage and submits `_corrective_sell` without waiting for the stop to become terminal. The exit path explicitly waits for this state, but the coverage path does not.

Potential impact if confirmed: The pending stop and corrective SELL could both execute, selling more shares than held and creating a short position or accounting mismatch.

Investigation and conditional remediation: Verify this against the current code using a partial-fill/cancel race where the stop remains `pending_cancel` during regular hours. Only if confirmed, wait for the stop cancellation to become terminal before submitting the corrective SELL, and add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Existing attached-order tests cover cancellation races and corrective SELLs, but no test was found covering a `pending_cancel` stop competing with corrective recovery.

Resolution (fix commit `c0d57c1`): Confirmed. `_read_view` counts only `_WORKING` stops in `view.stops`, so a stop in `pending_cancel` gave `covered == 0`, and `_manage_one` sent a corrective SELL for the full holding while the stop could still fill. `_corrective_sell` now re-reads every SELL in `pending_cancel` before it submits a new attempt. While any of them is not terminal, it defers the SELL and records `waiting_for_cancel`. Once they are all terminal, it recomputes the held and uncovered quantities so it does not resell shares that a stop sold before its cancel. Regression test `test_coverage_gap_waits_for_a_pending_stop_cancel_before_the_corrective_sell` (`tests/unit/test_attached_order_review_fixes.py`): it puts the leg into `pending_cancel` in session and checks that two passes place no SELL. After the cancel settles, it checks that exactly one 1-share corrective SELL is placed. The test fails without the fix.

### [P1] Investigate: historical earnings guard uses future-filed reports

Commit: `1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf`

Location: `src/trading_research/strategies/earnings_dates.py:118-125`

Concern: Verify whether backtests filter SEC earnings rows by when the filing became available relative to each historical signal session.

Evidence: `load_earnings_dates` loads every `report_date` from the complete CSV and ignores `captured_at`/filing availability. `earnings_window_covered` then uses future report dates to establish coverage for earlier historical entries. Current research documentation acknowledges these are actual filed dates standing in for the historical scheduled calendar.

Potential impact if confirmed: Historical signals can be marked earnings-covered using information unavailable at the decision time, producing look-ahead-biased eligibility, trade counts, and acceptance-gate metrics.

Investigation and conditional remediation: Verify this against the current data contract and intended historical point-in-time semantics. Only if confirmed, filter or reconstruct earnings evidence using availability timestamps and add a regression test proving a later-filed report cannot establish earlier coverage. If the documented approximation is intentionally accepted, record that evidence and leave the code unchanged.

Validation: Reviewed `load_earnings_dates`, `earnings_window_covered`, the Step 5/7 runbooks, and the current volatile-swing research plan.

Tests or diagnostics run:

- Attempted the relevant unit-test suites with `pytest`; collection could not start because the read-only environment had no usable temporary directory.
- Ran `git diff --check`; it reported trailing whitespace in the committed asset CSV, which was not treated as a finding.
- No files were modified.

Resolution (fix commit `c0d57c1`): The look-ahead is real but intentional, so the guard logic is unchanged and the report now discloses it. `earnings_window_covered` documents that filed dates stand in for the scheduled calendar, and the live path reads a point-in-time `--upcoming-earnings-csv`. Filtering on `captured_at` cannot rebuild a historical schedule, because it records when the CSV was scraped, not when a filing became known. Every historical signal would lose coverage. `MAX_REPORT_GAP_DAYS` (130) already stops a far-future filing from establishing coverage. What was missing was any disclosure in the report the operator uses to judge the gate. `BASE_CAVEATS` in `volatile_swing_report.py` now states the approximation and its bound. `docs/runbooks/strategy-backtesting.md` says to treat eligibility and trade counts as optimistic. Regression test `test_report_discloses_that_the_historical_earnings_guard_is_not_point_in_time` (`tests/unit/test_volatile_swing_baselines.py`).

Validation: `nox -s ci` passed (tests 5101 passed and 213 skipped, paper_tests 267 passed, safety_typecheck 0 errors, migration_smoke OK). `scripts/check_links.sh` reported 0 errors. No credentialed tests, broker operations, schedulers, orders or model calls were run.

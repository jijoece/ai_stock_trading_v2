# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `a8fc946a6f27feb3719de8c26457e30e92e5256c`
- Subject: Record review resolution for 3ef474a in REVIEW_FINDINGS.md
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c,2065cff7e9d3bfe7b81b8b948616c81ee1db57e9,3ef474a3658d11e76713fe1eda5d8355381d740c,167ac4d5caf4c2de1330b89be3ae8b71af99c707,a8fc946a6f27feb3719de8c26457e30e92e5256c
- Review scope: INCREMENTAL
- Fix round: 2
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: dbc0aa297a1b315bbbcb2c50a6ea38ce621b590d

## Findings

### [P1] Investigate: GTC stop replacements disappear from order reconstruction

Commit: `6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c`

Location: `src/trading_research/paper_books/attached_order_manager.py:757-803, 1131-1140`

Concern: Verify whether an aged stop replacement remains visible to later management and reconciliation passes.

Evidence: Replacement orders are created with client IDs using kind `s`, but `_read_view()` only loads child kinds `r`, `c`, and `x`. The replacement is therefore omitted from `view.stops` and `view.sells`.

Potential impact if confirmed: After a successful GTC replacement, the manager can report the held position as uncovered, raise a false coverage incident, fail to record fills on the replacement stop, or issue unnecessary corrective sells. Reconciliation also cannot verify or clean up the replacement order.

Investigation and conditional remediation: Verify this against the current code first with a deterministic gateway whose stop crosses the age threshold, followed by management and reconciliation. If confirmed, make replacement persistence and reconstruction use the same child-order kind and add regression coverage for replacement, subsequent fill recording, and reconciliation. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Static inspection and `git blame` confirm the mismatch; no targeted test currently covers the manager’s GTC-age replacement path.

Resolution (fix round 2): Confirmed for a broker that does not nest a leg's replacement under its parent. Both fake brokers (deterministic gateway and the Lumibot test client) do nest it, which is why the existing GTC-age test passed. With a non-nesting gateway, the next pass reported `MISMATCH` ("stop leg missing or looser than the signal stop"), and coverage, fill recording and reconciliation could not see the replacement. Fix in `_read_view()`: every SELL leg and every re-placed (`r`) stop is followed through `replaced_by` (bounded to 10 hops, each broker order counted once). A replacement reached only through the chain is added to the view's tree as a leg of its parent, so `_check_entry_tree`, the grace re-read and the orphan sweep see the live stop. The `s` replacement is still not written to the local event log; reconstruction relies on the broker's `replaced_by` link, the same way `r` stops already did. Regression tests in `tests/unit/test_attached_order_manager.py`: `test_gtc_replacement_not_nested_under_the_parent_stays_tracked` (non-nesting broker across repeated refreshes: `OK` held 1 covered 1, no entry halt, reconciliation consistent, replacement fill recorded and position closed; fails on the reviewed code) and `test_nested_gtc_replacement_is_counted_once`.

### [P2] Investigate: historical earnings coverage uses future filings at earlier decisions

Commit: `1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf`

Location: `src/trading_research/strategies/volatile_swing.py:136-153, 318-327`; `src/trading_research/backtesting/volatile_swing_step7.py:445-454`

Concern: Verify whether the backtest is allowed to use earnings reports that were not knowable on the simulated signal date.

Evidence: The sweep loads the complete earnings CSV once, then passes all dates to every historical strategy evaluation. `earnings_window_covered()` uses the next recorded report after the holding window to establish coverage, even when that filing occurs years after the simulated decision.

Potential impact if confirmed: Historical entries can be admitted based on future SEC filings, so the backtest’s eligibility and results are not reproducible by a live point-in-time process. The earnings guard may therefore overstate executable historical performance.

Investigation and conditional remediation: Verify this against the current data contract and intended publication-time semantics first, using a signal date whose bracketing report occurs later than that decision. If confirmed, restrict earnings inputs to reports available by the decision timestamp or store/use filing availability timestamps, and add regression coverage proving future filings cannot establish historical coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Static inspection, commit blame, and existing tests confirm that future-only earnings dates are treated as uncovered, but no test verifies that future dates cannot establish coverage when an earlier report also exists.

Resolution (fix round 2): Disproved as stated; application logic left unchanged. `earnings_window_covered()` takes the first report after the window, but accepts it only if it is at most `MAX_REPORT_GAP_DAYS` (130) days after the last report before the decision. A filing years later therefore never establishes coverage. The bracketing report always lies within one report gap of the signal date. The suggested remedy, restricting inputs to filings available by the decision date, would make coverage unsatisfiable: every window needs a report after it. The real residual approximation is that the CSV holds actual SEC 8-K Item 2.02 filing dates, standing in for the scheduled calendar a live process would read. That is already recorded as a research item in the volatile_swing v2 research plan (R2: label as approximation, ±2-session sensitivity run), and this session leaves it there. The `earnings_window_covered` docstring now states the bound and the approximation. Regression test: `test_a_report_years_after_the_decision_never_establishes_coverage` in `tests/unit/test_volatile_swing_strategy.py`. It covers reports 1, 2 and 5 years later with earlier reports present, and checks across 867 sampled dates that every covered date's bracketing report is within `MAX_REPORT_GAP_DAYS` of the decision.

Fix-round 2 validation: `nox -s tests -- tests/unit/test_attached_order_manager.py tests/unit/test_volatile_swing_strategy.py` (108 passed); `nox -s ci` succeeded (tests 5041 passed / 213 skipped, paper_tests 267 passed, safety_typecheck 0 errors, migration_smoke succeeded).

Tests or diagnostics run:

- Inspected all 13 requested commits chronologically and the final cumulative diff.
- Reviewed current order-management, runtime, backtesting, earnings, configuration, runbook, ADR, and test code.
- Ran `git diff --check`; it reported trailing whitespace in the committed asset CSV.
- Attempted targeted pytest execution; it was blocked because the read-only environment has no usable temporary directory.

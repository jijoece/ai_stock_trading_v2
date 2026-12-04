# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `3ef474a3658d11e76713fe1eda5d8355381d740c`
- Subject: Record review fixes for 6a4d23c in REVIEW_FINDINGS.md
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c,2065cff7e9d3bfe7b81b8b948616c81ee1db57e9,3ef474a3658d11e76713fe1eda5d8355381d740c
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: 167ac4d5caf4c2de1330b89be3ae8b71af99c707

## Findings

### [P1] Investigate: validity-window cancellation can miss a fill and leave shares without protection

Commit: 6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c

Location: `src/trading_research/paper_books/attached_order_manager.py:1084-1110`

Concern: Verify whether a parent order can fill during validity-window cancellation and have the newly observed position ignored.

Evidence: `_manage_one()` creates `view` before cancellation. After `_cancel_and_confirm()` it rereads the order at lines 1094–1096, but discards that refreshed view. Coverage then uses the stale `view.held` and `view.covered` at lines 1103–1110. A partial fill occurring during cancellation can therefore be absent from coverage handling.

Potential impact if confirmed: The manager may leave newly filled shares without an active stop or corrective SELL, creating an unprotected paper position and incorrect reconciliation state when the Stage 6 hard gate is eventually opened.

Investigation and conditional remediation: Verify this against the current code first with a deterministic broker that fills the parent during cancellation. If confirmed, replace the stale view with the refreshed observation and add regression coverage for fills racing with validity cancellation. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Tests were not run because the read-only sandbox cannot create the temporary/cache files required by Nox or pytest. `git diff --check` was run; it reported existing trailing whitespace in the committed CSV.

Resolution (fix round 1): Disproved against the reviewed code; application code left unchanged. `_manage_one()` rebinds `view = _view(conn, runtime, book_id=book_id, plan=plan)` right after `_cancel_and_confirm()` (line 1094), so step 3's `view.held` / `view.covered` / `view.tree` come from the post-cancel broker read, not the pre-cancel snapshot. Regression tests in `tests/unit/test_attached_order_manager.py` fill the parent between the pre-cancel read and the CANCEL request: a full fill is covered by its live leg (`OK`, held 1, covered 1), and a partial fill under `HELD_UNTIL_COMPLETE` is flagged as `COVERAGE_GAP` (uncovered 2, entries halted, corrective SELL deferred outside the session). Validation: `nox -s tests -- tests/unit/test_attached_order_manager.py` (40 passed); `nox -s ci` (tests, paper_tests, safety_typecheck, migration_smoke all succeeded).

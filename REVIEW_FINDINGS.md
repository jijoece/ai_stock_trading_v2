# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `acc0bb85c79bc6fad721fa9a75195b0ef29ad4d7`
- Subject: Harden attached-order exits, fill times and OTO acknowledgement (PR 47 review)
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c,2065cff7e9d3bfe7b81b8b948616c81ee1db57e9,3ef474a3658d11e76713fe1eda5d8355381d740c,167ac4d5caf4c2de1330b89be3ae8b71af99c707,a8fc946a6f27feb3719de8c26457e30e92e5256c,dbc0aa297a1b315bbbcb2c50a6ea38ce621b590d,6b333456d1b5d905b0fa57c05a2b5c0c4968c05b,2461e95a8d2fa0132a627be22c47d3222909656d,1dbaeac91eb9767985e2c140ee8827b2e0362d30,acc0bb85c79bc6fad721fa9a75195b0ef29ad4d7
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: e99f87dda72b2b5ff0929f41952303494befbeee

## Findings

### [P1] Investigate: corrective liquidation cannot recover after rejection or partial fill

Commit: `6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c`

Location: `src/trading_research/paper_books/attached_order_manager.py:1209-1226,858-879`

Concern: Verify that a rejected or partially filled corrective SELL can be retried for the remaining uncovered quantity.

Evidence: Coverage-gap handling always submits corrective order ordinal `1`. Once that client order has an event, `_child_order()` only looks it up and never creates a new order. Later passes therefore reuse the same rejected or partially filled SELL while the uncovered quantity remains.

Potential impact if confirmed: A broker-held position can remain unprotected, with no successful liquidation and new entries blocked indefinitely.

Investigation and conditional remediation: Verify this against the current code and broker-state transitions first, including definitive rejection and partial-fill cases. Only if confirmed, implement retry-safe identities for residual corrective quantities and add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Inspected the full commit range, current manager, runtime, tests, configuration, ADR/runbook references, and prior review findings. `git diff --check` completed with pre-existing whitespace warnings in `data/alpaca-assets.csv`. Tests were not run because the read-only environment cannot create the temporary/cache files required by Nox or pytest. No files, brokers, credentials, schedulers, models, or orders were modified or invoked.

Resolution (fix commit `e99f87d`): Confirmed. `_manage_one` always submitted corrective ordinal `1`, and `_child_order` only looks up an id that already has an event. A rejected corrective, at submission or asynchronously after acceptance, was therefore never followed by another. A second defect hid the partial-fill case: `external_broker._TRANSITIONS` did not allow `PARTIALLY_FILLED -> EXPIRED`. A partly filled DAY corrective that expired at the close could not be recorded as ended, and its local event stayed `PARTIALLY_FILLED` for good. Fix:

- New `_corrective_sell()` in `attached_order_manager.py`. It looks up the latest attempt first and never resubmits it. Only after that attempt is locally terminal does it re-read the view and broker position and submit ordinal n+1, sized to the quantity still uncovered.
- An attempt in `UNKNOWN_REQUIRES_RECONCILIATION` is not terminal, so it blocks a new one.
- Attempts are capped at `_MAX_CORRECTIVE_ATTEMPTS = 3`. Past that, the coverage-gap incident stays open with `corrective_attempts_exhausted` for the operator.
- `PARTIALLY_FILLED -> EXPIRED` is now an allowed transition. It releases the reservation the same way the existing `PARTIALLY_FILLED -> CANCELLED` does.

Note for reviewers: ADR 0010 says "once per incident". Here that is read as one *working* corrective at a time, with a bounded retry only after the broker shows the previous one ended. This follows the ADR's "if correction fails, keep the book paused and escalate".

Regression tests:

- `tests/unit/test_attached_order_manager.py`:
  - `test_rejected_corrective_sell_is_retried_under_a_new_id[at_submission|after_acceptance]`
  - `test_partly_filled_corrective_that_expires_is_followed_by_one_for_the_rest`
  - `test_corrective_attempts_are_bounded`
  - `test_corrective_with_an_unknown_outcome_is_looked_up_never_replaced`
- `tests/unit/test_external_paper_broker.py`: `test_partly_filled_day_order_that_expires_records_expired_and_releases_only_the_remainder`

All but the unknown-outcome guard fail on the reviewed code.

Fix validation: `pytest tests/unit/test_attached_order_manager.py` (47 passed). `nox -s ci` succeeded: tests 5080 passed / 213 skipped, paper_tests 267 passed, safety_typecheck 0 errors, migration_smoke succeeded.

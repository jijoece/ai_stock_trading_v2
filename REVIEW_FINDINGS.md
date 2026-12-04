# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c`
- Subject: Add volatile_swing paper wiring with broker-held GTC stops on Alpaca paper (volatile-swing Step 6)
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648,6e846071a767fa87ea659cbf499530f77a1a86b8,1b4a46315cf84bcceb2e5ebdf56d2918d6a450bf,6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: 2065cff7e9d3bfe7b81b8b948616c81ee1db57e9

## Findings

### [P1] Investigate: attached broker fills are not synchronized into the local paper-book ledger

Commit: 6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c

Location: src/trading_research/paper_books/attached_order_manager.py:1369-1374; docs/runbooks/strategy-paper-testing.md:437-443

Concern: Verify that the enabled attached-order path updates local positions, cash, intent status, and risk-breaker state after broker fills.

Evidence: `record_broker_fills()` only appends to `paper_external_broker_fills`; it explicitly does not apply fills to the local ledger. The runbook confirms broker fills, signal exits, time stops, cash, and drawdown state are not bridged.

Potential impact if confirmed: Enabling Stage 6 can leave the local book unaware of broker-held positions, causing incorrect risk accounting, missed exits, stale breakers, and potentially duplicate entries.

Investigation and conditional remediation: Verify this against the current Stage 6 execution path first. If confirmed, integrate an idempotent external-fill application path for entries, stops, corrective sells, and exits, then add regression coverage for partial fills, stop fills, and local risk-state updates. If Stage 6 is intentionally impossible to enable until a separate bridge exists, document and enforce that hard block.

Validation: Run targeted attached-order, ledger, lifecycle, and reconciliation tests once a writable test environment is available.

### [P2] Investigate: overnight GTC evidence accepts an observation timestamp from the placement session

Commit: 6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c

Location: src/trading_research/paper_books/attached_order_manager.py:198-205

Concern: Verify that the evidence validator requires `observed_at` to occur during the declared `observed_session`, rather than merely requiring a later declared date.

Evidence: Validation checks `observed_session > placed_session`, `observed_at > placed_at`, and `observed_at >= placed_session` close. It never checks that `observed_at` falls on or after the observed session’s open. A record can therefore declare the next session while using a timestamp shortly after the placement session close and still pass the broker-action gate.

Potential impact if confirmed: The Stage 6 gate could be opened without proving that the GTC stop survived into a later trading session.

Investigation and conditional remediation: Verify the evidence schema and operator workflow against current code first. If confirmed, require timestamp/session consistency and add malformed-evidence regression tests. If another trusted producer guarantees this invariant, document that evidence and leave the code unchanged.

Validation: Exercise `load_overnight_gtc_evidence()` with a later `observed_session` but same-session `observed_at`; it should fail closed.

Tests or diagnostics run:

- Inspected all nine Claude-authored commits chronologically through reviewed HEAD.
- Reviewed current code, tests, configuration, ADR/runbook references, and prior `REVIEW_FINDINGS.md`.
- `git diff --check 9ee0f93c45181ff7aee3a1b377d4ce096fd2cbaf..6a4d23c396555f79d1a67a2b6af3bf52b57b1d3c` (reported existing CRLF/trailing-whitespace warnings in the committed CSV).
- Tests were not run because the read-only sandbox cannot create the temporary/cache files required by Nox/pytest.
- No files, brokers, credentials, schedulers, models, orders, or external services were modified or accessed.

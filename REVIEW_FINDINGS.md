# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-v2`
- Reviewed HEAD: `35c24dd4ec7a0f792c496b5c94d6b9ec853c6a45`
- Subject: Record the clean automated review of 7f236c0
- Claude commits reviewed: ae2ad4ed2709060601e881d833ffb93da29d0368,35c24dd4ec7a0f792c496b5c94d6b9ec853c6a45
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P2
- Finding count: 0
- Fix commit: 755b493d9a3760a7d158a776ea9767589df573b8

## Findings

### [P2] Investigate: opening drawdown breaches repaired intraday are omitted from the breach ledger

Commit: `ae2ad4ed2709060601e881d833ffb93da29d0368`

Location: `src/trading_research/backtesting/engine.py:453-459`

Concern: Verify whether `drawdown_breach_sessions` must include opening breaches detected by the new latch logic, even when an intraday target later repairs equity.

Evidence: The latch checks both `current_drawdown` and `open_drawdown`, but `breach_sessions` records only `current_drawdown`. Since existing positions are processed before these lines, an intraday target can repair `current_drawdown` while `open_drawdown` remains beyond the limit. Downstream diagnostics consume only `drawdown_breach_sessions`.

Potential impact if confirmed: Risk reports may omit genuine opening breaches, understate positions exposed during those breaches, and incorrectly calculate recovery timing.

Investigation and conditional remediation: Verify this scenario against the current reporting contract first. If confirmed, record opening breaches in the ledger and add regression coverage for an opening breach repaired by an intraday exit. If disproved or already fixed elsewhere, document the evidence and leave the code unchanged.

Validation: Add a focused test asserting both the latch session and `drawdown_breach_sessions` for the repaired-opening scenario.

Tests or diagnostics run:

- Reviewed both commits chronologically and inspected relevant engine, tests, configuration, research-plan, and runbook code.
- `git diff --check` — passed.
- AST parsing of changed Python files — passed.
- Targeted Nox tests were not run because the workspace is read-only and the test runner requires temporary/artifact writes.
- No files modified; no broker, credentialed, scheduler, model, GitHub, or order operations performed.

# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `fix-next-open-gap-stop`
- Reviewed HEAD: `26bc91e35b8aa1aca7c77e366316f9f05a8f2ad2`
- Subject: Record the fix of the broad ATR exception review finding
- Claude commits reviewed: 9c916406ecf5e1f51188121e1184c87f91bdbebc,40e56870626e3a7380b755310a5ff206516eb739,26bc91e35b8aa1aca7c77e366316f9f05a8f2ad2
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P2
- Finding count: 0
- Fix commit: 2ac5d99f843d68ea75eb293af24ec7127a7a04cc

## Findings

### [P2] Investigate: ATR fallback admits invalid ordinary limit entries

Commit: `9c916406ecf5e1f51188121e1184c87f91bdbebc`

Location: `src/trading_research/backtesting/engine.py:560-575`

Concern: Verify whether the fallback is intended to apply only to `next_open` market entries. The branch is selected solely when `fill_price - ATR × stop_multiple <= 0`; it does not check `market_entry`.

Evidence: A limit signal with `limit_price=3`, an entry-bar low of `2.5`, ATR `2`, stop multiple `2`, and strategy stop `1` reaches this branch. The code then admits the limit trade using the strategy stop, although the prior behavior rejected it via `IndicatorError`. The comment and research plan state that this case is specific to a market-at-open gap.

Potential impact if confirmed: Default limit-based backtests can silently admit trades with invalid generic ATR levels, changing historical fills, position sizing, and strategy results outside the intended `next_open` fix.

Investigation and conditional remediation: Verify this concern against the current code first with an ordinary `limit_at_signal_close` fixture whose fill makes the ATR stop non-positive. Only if confirmed, restrict the fallback to `market_entry`/`next_open` or otherwise preserve the intended limit-entry behavior, and add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Reviewed all three commits chronologically, current engine/configuration/contracts, research plan, runbook, and relevant tests. `git diff --check` passed. AST parsing of changed Python files passed. Nox/pytest were not run because the workspace is read-only and test execution requires temporary/artifact writes. No files were modified; no broker, credentialed, scheduler, model, GitHub, or order operations were performed.

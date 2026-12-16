# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-v2`
- Reviewed HEAD: `74ff907400cdf2402c7c3b85474691c10371432a`
- Subject: Record the clean automated review of the next_open fix
- Claude commits reviewed: 811fc79ee12f72808033423160f8f0707073d2cb,74ff907400cdf2402c7c3b85474691c10371432a
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: d01921122e81cde3d8196fd830a1eae5053f75c1

## Findings

### [P1] Investigate: Mixed entry-order sorting may violate the frozen combined-book slot priority

Commit: 811fc79ee12f72808033423160f8f0707073d2cb

Location: `src/trading_research/backtesting/engine.py:449-452`; `src/trading_research/backtesting/volatile_swing_v2.py:1118-1135`

Concern: Verify whether sorting every `next_open` signal ahead of every limit signal overrides the required combined-book ranking.

Evidence: `_book_signals()` assigns `entry_priority` according to leg/rank order, while the current runbook requires all `trend_pullback` signals to receive slots before `sector_reversal` signals. The new engine sort ignores that priority across entry-order types and globally promotes `next_open` signals.

Potential impact if confirmed: A lower-priority `next_open` candidate could displace a higher-priority limit candidate in the shared six-position book, changing allocation, backtest results, and frozen holdout comparability.

Investigation and conditional remediation: Verify this behavior against the current combined-book contract and intended execution model first. If confirmed, fix the ordering semantics and add regression coverage for mixed ranked signals; if disproved or already resolved elsewhere, document the evidence and leave the code unchanged.

Validation: Source inspection and AST parsing completed. `nox -s tests -- tests/unit/test_engine_v2_options.py` and direct pytest could not start because no usable temporary directory was available. No credentialed tests, broker operations, model calls, scheduler activation, or external orders were run.

Tests or diagnostics run:

- `git diff --check` — only reported an existing blank line at EOF in `REVIEW_FINDINGS.md`.
- AST parsing of changed Python files.
- Targeted Nox and pytest attempts — blocked before test execution by the environment’s missing temporary directory.

Resolution (fix commit `d01921122e81cde3d8196fd830a1eae5053f75c1`): confirmed. Each candidate registers both a
`limit` and a `next_open` variant and winners are chosen independently, so the combined book can pair a
`trend_pullback` limit leg with a `sector_reversal` next_open leg; the global next_open-first sort then let the
lower-ranked next_open take the slot `SLOT_ORDER_RULE` gives the higher-ranked limit. A next_open entry is still
admitted at the open (no dependence on the session's low), but it now counts every higher-ranked same-session
limit entry for a symbol not held at the open as a taken slot, filled or not. Regression tests in
`tests/unit/test_engine_v2_options.py`. `nox -s ci`: success.

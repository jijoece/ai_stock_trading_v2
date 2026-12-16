# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-v2`
- Reviewed HEAD: `88bb68c12b4f6f5bd97e39706267c1ad0048da57`
- Subject: Record the fix of the combined-book slot-order review finding
- Claude commits reviewed: 811fc79ee12f72808033423160f8f0707073d2cb,74ff907400cdf2402c7c3b85474691c10371432a,d01921122e81cde3d8196fd830a1eae5053f75c1,88bb68c12b4f6f5bd97e39706267c1ad0048da57
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: a7292f9543edb213648ad0683caa90a9220191e1

## Findings

### [P1] Investigate: Same-symbol `next_open` can displace a higher-ranked limit signal

Commit: `d01921122e81cde3d8196fd830a1eae5053f75c1`

Location: `src/trading_research/backtesting/engine.py:456-470`

Concern: Verify whether a lower-ranked `next_open` signal for the same symbol can bypass a higher-ranked limit signal.

Evidence: `reserved_ahead` computes `len(limits_ahead - {signal.symbol})`, explicitly removing the current symbol. With a higher-ranked limit and lower-ranked `next_open` for the same symbol, the opening order receives no reservation, fills first, and the later limit is rejected as `POSITION_ALREADY_OPEN`. This conflicts with the stated contract that a higher-ranked limit “is never displaced.” `_book_signals()` permits same-symbol signals across candidate legs.

Potential impact if confirmed: Combined-book allocation can violate `SLOT_ORDER_RULE`, changing selected positions and backtest results when both strategies emit the same symbol.

Investigation and conditional remediation: Verify this scenario against the current combined-book contract and intended same-symbol resolution first. If confirmed, fix admission so the higher-ranked signal retains precedence across entry-order types and add regression coverage for same-symbol mixed-order signals. If disproved or already resolved elsewhere, document the evidence and leave the code unchanged.

Validation: The existing tests cover mixed symbols only (`tests/unit/test_engine_v2_options.py:298-322`) and do not cover same-symbol candidates.

Tests or diagnostics run:

- `nox -s tests -- tests/unit/test_engine_v2_options.py` — blocked before test execution because no usable temporary directory was available.
- Python AST parsing of changed Python files — passed.
- `git diff --check` — passed.
- No credentialed tests, broker operations, model calls, scheduler activation, or external orders were run.

Resolution (fix commit `a7292f9543edb213648ad0683caa90a9220191e1`): confirmed. With a rank-0 limit and a
rank-1 next_open for the same symbol, `reserved_ahead` dropped that symbol, so the next_open bought at the
open and the limit was then rejected as `POSITION_ALREADY_OPEN`, contrary to `SLOT_ORDER_RULE`. A
higher-ranked limit now claims its symbol at the open, filled or not, and the lower-ranked next_open for
that symbol is refused as `POSITION_ALREADY_OPEN` without looking at the session's low. A higher-ranked
next_open still takes precedence over a same-symbol limit. The reservation maps are now keyed by signal
identity instead of `signal_id`. Regression tests in `tests/unit/test_engine_v2_options.py` (same-symbol
limit fills or not, with one slot or no limit; same-symbol next_open first; the refused same-symbol
next_open reserves no extra slot) fail without the fix. `nox -s tests -- tests/unit/test_engine_v2_options.py`:
40 passed. `nox -s ci` (tests, paper_tests, safety_typecheck, migration_smoke): success.

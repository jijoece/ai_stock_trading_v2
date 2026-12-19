# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `fix-next-open-gap-stop`
- Reviewed HEAD: `9c916406ecf5e1f51188121e1184c87f91bdbebc`
- Subject: Reject or keep the strategy stop when a next_open gap down zeroes the ATR stop
- Claude commits reviewed: 9c916406ecf5e1f51188121e1184c87f91bdbebc
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P2
- Finding count: 0
- Fix commit: 40e56870626e3a7380b755310a5ff206516eb739

## Findings

### [P2] Investigate: broad ATR exception handling can admit invalid risk configurations

Commit: `9c916406ecf5e1f51188121e1184c87f91bdbebc`

Location: `src/trading_research/backtesting/engine.py:560-573`

Concern: Verify that catching every `IndicatorError` is limited to the intended gap-down stop case. `atr_risk_levels()` also raises for invalid stop/target multiples and other invalid risk levels, but this fallback accepts the trade whenever `initial_stop_reference` exists.

Evidence: `BacktestConfiguration` currently accepts `initial_target_multiple=Decimal("0")`. `atr_risk_levels()` then raises, after which the new code substitutes the strategy stop and computes `target = fill_price + atr * 0`. The trade can proceed with an invalid target; with `use_target=True`, that target equals the entry price.

Potential impact if confirmed: Backtests can silently produce fills and exits under invalid ATR configuration instead of failing or rejecting the signal, corrupting risk sizing, target behavior, and strategy-selection results.

Investigation and conditional remediation: Verify this concern against the current code first by exercising zero/negative stop and target multiples with and without a strategy stop, and distinguish those failures from the valid “ATR stop is non-positive because of a next-open gap” case. Only if confirmed, narrow the exception handling or validate the resulting levels/configuration, and add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: The committed gap-down tests were inspected. `git diff --check` passed. A direct diagnostic confirmed that `BacktestConfiguration` accepts `initial_target_multiple=0` while `atr_risk_levels()` raises `IndicatorError`. Canonical `nox -s tests -- tests/unit/test_engine_v2_options.py` and direct pytest could not start because the environment has no usable temporary directory.

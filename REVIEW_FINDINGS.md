# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-plan`
- Reviewed HEAD: `61e5da1479290e98d35d432598424801e4839648`
- Subject: Exclude non-ticker symbols from the volatile universe and record Step 1 coverage counts
- Claude commits reviewed: 3c657f4a0ce898a88efeac9e827a80e55de76d61,33e8852e95a6b47b580b43f57573540413c7ac5c,8c1d894cf50a7929c1eb12632fe622aaa1c60736,893e600613d24675a91220ebece699264d3a0c26,269b4ba7a6caaf12f782b48a8b1001454b54918f,61e5da1479290e98d35d432598424801e4839648
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: NEEDS_FIXES
- Highest priority: P1
- Finding count: 3

## Findings

### [P1] Investigate: earnings coverage may fail open outside the CSV’s recorded date range

Commit: 33e8852e95a6b47b580b43f57573540413c7ac5c

Location: src/trading_research/strategies/volatile_swing.py:114-121

Concern: Investigate whether a symbol is incorrectly treated as having complete earnings coverage for the entire backtest merely because the CSV contains any row for that symbol.

Evidence: `earnings_inputs()` reduces coverage to a symbol-level set without recording temporal bounds. The entry guard at lines 270-275 therefore considers a covered symbol clear whenever none of its recorded dates intersects the holding window. At reviewed HEAD, `data/earnings.csv` contains 134 rows for 34 symbols covering only 2025-12-10 through 2026-11-19, while the registered in-sample window begins in 2018 and out-of-sample begins in 2024. For those 34 symbols, missing 2018–2025 earnings dates are consequently interpreted as “no earnings,” not “coverage unavailable.” Existing tests verify absent-symbol behavior but not gaps before, after, or within a symbol’s coverage interval.

Potential impact if confirmed: Trades can enter across unrecorded earnings events, materially changing fills, stops, returns, tuning winners, and the single out-of-sample gate. This violates the stated fail-closed earnings guard.

Investigation and conditional remediation: Verify the concern against the current CSV contract and intended definition of coverage first. If confirmed, represent and validate explicit coverage intervals—or require complete event coverage for every evaluated holding window—and return `earnings_not_covered` when the window is not demonstrably covered. Add regression coverage for symbols with only future rows, only historical rows, and internal date gaps. If another authoritative input already proves full coverage, document that evidence and leave the code unchanged.

Validation: Add a test where a symbol has one 2025 earnings row but is evaluated in 2018; it should fail closed unless a separate coverage declaration proves that 2018 window complete. Re-run `nox -s tests -- tests/unit/test_volatile_swing_strategy.py tests/unit/test_volatile_swing_step7.py`.

### [P1] Investigate: unresolved delisted positions may be valued indefinitely at stale prices without failing the gate

Commit: 893e600613d24675a91220ebece699264d3a0c26

Location: src/trading_research/backtesting/volatile_swing_baselines.py:250-266

Concern: Investigate whether a volatile-swing run can receive a PASS while holding a delisted symbol whose bars ended before the backtest window.

Evidence: The new workflow intentionally includes inactive symbols. In the shared engine, a missing bar for an open position records `MISSING_POSITION_BAR`, leaves the position open, and subsequent equity marks fall back to `previous_closes`. `summarize_backtest()` omits `unresolved_evaluations` and `unresolved_count`; the report gate consumes only trades, expectancy, Sharpe, drawdown, and baselines. Thus a terminally missing position can remain valued at its last close rather than realizing a delisting loss or invalidating the run.

Potential impact if confirmed: Returns, drawdown, expectancy, tuning selection, and the OOS verdict may be materially overstated precisely for the delisted names added to reduce survivorship bias.

Investigation and conditional remediation: Verify this behavior against a current-head fixture where an entered inactive symbol stops producing bars. If confirmed, define a conservative terminal-value/delisting policy or make any unresolved open-position valuation fail the tuning and OOS gates; expose the unresolved count in summaries and add regression coverage. If the provider guarantees a reliable terminal bar or another layer already invalidates such runs, document that evidence and leave the code unchanged.

Validation: Backtest an entered symbol whose series terminates mid-window and assert either a documented conservative close/write-down or a fail-closed, non-PASS result. Re-run `nox -s tests -- tests/unit/test_volatile_swing_baselines.py tests/unit/test_volatile_swing_step7.py`.

### [P2] Investigate: open-slot admission does not preserve the preregistered candidate ranking

Commit: 893e600613d24675a91220ebece699264d3a0c26

Location: src/trading_research/backtesting/volatile_swing_report.py:256-265

Concern: Investigate whether the wrong candidate is admitted when existing positions leave fewer slots than the daily pre-cap.

Evidence: `_rank_and_cap()` rank-orders candidates but retains up to the absolute `max_open_positions` every session, without knowing currently occupied slots. The shared engine subsequently sorts all signals by `(generated_after_session, signal_id)` before enforcing its position cap. Consequently, when six ranked signals are retained but only one slot is free, the admitted symbol is selected by content-derived signal ID rather than lowest RSI, closest range position, and symbol tie-break. The plan explicitly requires ranked slot filling. The report acknowledges this as an approximation, but the affected results feed tuning and the OOS acceptance gate.

Potential impact if confirmed: Portfolio composition and all downstream performance metrics can differ from the preregistered strategy, potentially changing the selected configuration or PASS/FAIL verdict.

Investigation and conditional remediation: Verify the concern against current HEAD with pre-existing positions and multiple same-session signals first. If confirmed, preserve the ranking through execution or make the engine accept an explicit priority/order while retaining deterministic behavior, then add end-to-end regression coverage. If engine execution already preserves the required order through another mechanism, document that evidence and leave the code unchanged.

Validation: Construct a run with five open positions and at least two ranked candidates for the sixth slot; assert the filled symbol is the strategy-ranked winner regardless of signal ID. Re-run `nox -s tests -- tests/unit/test_volatile_swing_strategy.py tests/unit/test_volatile_swing_engine_options.py tests/unit/test_volatile_swing_baselines.py`.

Tests or diagnostics run:

- Inspected every listed commit chronologically and verified findings against `61e5da1479290e98d35d432598424801e4839648`.
- Inspected current code, tests, configuration, plan, and backtesting runbook relevant to the findings.
- `nox -s tests -- tests/unit/test_volatile_universe.py tests/unit/test_volatile_swing_strategy.py tests/unit/test_volatile_swing_engine_options.py tests/unit/test_volatile_swing_baselines.py tests/unit/test_volatile_swing_step7.py` — did not run tests; Nox could not create its environment because the read-only sandbox had no writable temporary directory.
- Existing-venv pytest fallback with bytecode and cache writes disabled — also could not start because pytest capture required a writable temporary directory.
- No files, commits, external services, models, brokers, schedulers, or orders were modified or invoked.

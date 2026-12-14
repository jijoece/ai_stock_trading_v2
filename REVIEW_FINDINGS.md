# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-v2`
- Reviewed HEAD: `3b6827ba1544dc70a666252f0852d36d3c64bc8a`
- Subject: Build volatile-swing v2 research tooling (R0-R6, backtest only)
- Claude commits reviewed: 3b6827ba1544dc70a666252f0852d36d3c64bc8a
- Review scope: INCREMENTAL
- Fix round: 0
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P2
- Finding count: 0
- Fix commit: `19c1db79a1c0c45c75b01b8fc5106ed9d3b12cad`

## Findings

### [P2] Investigate: SIC refresh treats empty SIC values as complete

Commit: `3b6827ba1544dc70a666252f0852d36d3c64bc8a`

Location: `src/trading_research/evidence_providers/sec_earnings_dates.py:90`

Concern: Verify whether `require_sic=True` is intended to refetch files whose SIC field is present but empty.

Evidence: The fetcher writes `"sic": ""` when SEC provides no SIC, but `_is_done()` only checks whether `"sic"` exists. Such files are therefore treated as complete and never refetched; `write_sic_csv()` then omits them.

Potential impact if confirmed: Sector coverage can remain incomplete despite the runbook promising SIC enrichment, excluding symbols from `sector_reversal` and biasing research results.

Investigation and conditional remediation: Verify this against the current code and expected SEC payload behavior first. If confirmed, treat empty or invalid SIC values as incomplete, fix the completion check, and add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Add a test with an existing raw file containing `sic: ""` and assert `require_sic=True` performs a refresh.

### [P2] Investigate: duplicate peer returns can cause the sector-relative median to exclude the wrong stock

Commit: `3b6827ba1544dc70a666252f0852d36d3c64bc8a`

Location: `src/trading_research/strategies/sector_reversal.py:193-197`

Concern: Verify the peer-exclusion logic when multiple liquid stocks have identical returns.

Evidence: `bisect_left(group, value)` identifies only the first occurrence of a duplicated return. For a later symbol with the same return, the calculation removes another stock’s value while retaining the current stock’s own value.

Potential impact if confirmed: Relative returns, bottom-decile selection, and recovery-exit flags can be wrong for tied returns, changing entries and exits in the backtest.

Investigation and conditional remediation: Verify this against the current code first with duplicate-return fixtures. If confirmed, exclude the current symbol by identity rather than value and add regression coverage. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: Targeted pytest collection was blocked by the environment’s lack of a usable temporary directory. `git diff --check` found trailing whitespace in `REVIEW_FINDINGS.md`; this style issue is not reported as a finding. No files were modified; no broker, credentialed, model, scheduler, or order actions were performed.

## Fix Resolution

- SIC refresh (confirmed, fixed in `19c1db7`): `_is_done()` now requires a non-empty digit-string SIC when `require_sic=True`; files with a missing, empty, or invalid SIC are refetched. Regression: `tests/unit/test_sec_cik_lookup.py::test_sic_out_refetches_files_saved_with_an_empty_or_invalid_sic`.
- Tied peer returns (disproved, code unchanged): the peer list is sorted, so removing any one copy of a value equal to the stock's own return leaves the same multiset and the same median. Regression pinning this: `tests/unit/test_sector_reversal.py::test_tied_returns_exclude_exactly_one_copy_of_the_stock_itself`.
- Validation: `nox -s tests -- tests/unit/test_sec_cik_lookup.py tests/unit/test_sector_reversal.py` (50 passed); `nox -s ci` (tests 5385 passed / 213 skipped, paper_tests 267 passed, safety_typecheck 0 errors, migration_smoke OK).

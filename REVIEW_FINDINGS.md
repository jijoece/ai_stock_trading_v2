# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `intraday-gap-earnings-csv`
- Reviewed HEAD: `404284ed870ca5c7e522e5cc7016ae42b315d867`
- Subject: Record PR 45 unusable-history review fix pending re-review
- Claude commits reviewed: eca6a6462064bffcca45dc489f2090c670d21a8f,d6f099d76756c84a6a3b3840f5ba232ad2d5783e,a1be9f12090a8f4dddcd327fc76ffae4cabc1598,7f1c3bdac49635abbea85a47cc13ef7730d5a66d,1123d5d9ed7d8a49fb3f742373826addd0c69b86,415107a48bcf29c7be83a0862d514e6daa486437,54e9b7a39da368cd6c40e3051f6e54f81ead7922,3b4171de7105db1d82fcf0ed37c0f245f38d68c3,7a796f27fc8bc95a9bacd8b26523ead1bf8d7799,604e9f5acda53d9e104c2a8dfeecb05371543b32,404284ed870ca5c7e522e5cc7016ae42b315d867
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: 9e0d82a6853d2535eb9bead9a5b8c657fa246b29

## Findings

### [P1] Investigate: structurally valid FMP histories can silently remove an entire symbol

Commit: eca6a6462064bffcca45dc489f2090c670d21a8f

Location: src/trading_research/evidence_providers/earnings_export.py:209-217, src/trading_research/evidence_providers/earnings_export.py:446-449

Concern: Investigate whether a symbol whose FMP history has valid symbol/date fields but no usable EPS pair is incorrectly considered complete, allowing a successful CSV build that silently excludes the symbol.

Evidence: Fetch validation accepts a history when any row has the requested symbol and an ISO date, without requiring usable `epsActual` and `epsEstimated`. The raw file then makes `FetchSummary.complete` true. During the build, every such row is dropped as `missing_eps`, but the symbol is absent from all four incomplete-universe lists used by the CLI gate. If another symbol produces a row, the build succeeds and replaces the output with a narrowed universe. Later commits fixed empty histories and histories containing no valid symbol/date, but commit `604e9f5...` defines “usable” only through `_report_date`, so this path remains at reviewed HEAD. Existing tests cover empty and structurally unusable histories, not all-null EPS histories.

Potential impact if confirmed: Backtests can silently exclude companies with incomplete provider fundamentals while reporting a complete fetch and successful build, creating selection bias and compromising result integrity.

Investigation and conditional remediation: First verify the concern against current HEAD with a two-symbol fixture: one symbol has a matched SEC filing and valid EPS values; the other has matched SEC data and only correctly dated FMP rows with one or both EPS fields null. Confirm whether both fetches report complete and whether the build succeeds with only the first symbol. Only if confirmed, treat an all-unusable-EPS history as incomplete coverage during fetch and when reading legacy raw files, then add regression coverage for fresh and previously persisted histories. Histories containing at least one usable EPS pair should continue to permit individual null rows to be dropped. If the concern is disproved or an existing invariant already prevents the narrowed build, document that evidence and leave the code unchanged.

Validation: Add a regression test asserting that the described two-symbol build fails with `INCOMPLETE_RAW_DATA`, preserves any existing output, and requires an exact `--accept-missing` acknowledgment before exclusion. Also verify that mixed histories containing at least one valid EPS pair still build normally.

Tests or diagnostics run: Inspected every listed commit’s full diff chronologically and verified surviving behavior against HEAD `404284ed870ca5c7e522e5cc7016ae42b315d867`, relevant tests, current runbooks, and the strategy plan. Compiled the reviewed HEAD versions of `earnings_export.py` and `cli.py` successfully with `.venv/bin/python`. Repository tests were not run because the working tree already contains user modifications overlapping the reviewed files, and the environment is read-only.

Resolution (fix commit 9e0d82a6853d2535eb9bead9a5b8c657fa246b29): Confirmed. At reviewed HEAD, a two-symbol fixture with AAA carrying a valid report and BBB carrying only correctly dated rows with one or both EPS values null (matching SEC filings for both) saved BBB as complete during `fetch-fmp` and built a success-status CSV containing only AAA, with BBB absent from every incomplete-universe list. A usable FMP row now also needs a finite `epsActual` and `epsEstimated` (`_has_usable_row`). `fetch_fmp_earnings()` reports such a history as `failed: no_usable_rows` and keeps the previous file, and `build_earnings_rows()` lists a previously saved one under `symbols_with_unusable_fmp_history` (rows counted as `missing_eps`), which the `INCOMPLETE_RAW_DATA` gate counts and `--accept-missing` must name exactly. A history with at least one usable pair is still saved whole and builds normally, dropping its null rows. Regression tests: `test_fetch_fmp_history_without_a_usable_eps_pair_is_a_failure_not_a_saved_file`, `test_cli_fmp_history_without_a_usable_eps_pair_cannot_silently_narrow_the_universe`, `test_build_mixed_history_with_one_usable_eps_pair_builds_normally`. `nox -s tests -- tests/unit/test_earnings_export.py` passed (47); `nox -s ci` passed (tests 4440 passed / 213 skipped, paper_tests 160 passed, safety_typecheck 0 errors, migration_smoke). Validated in a clean worktree at the fix commit, because the main working tree holds unrelated uncommitted edits to the same files, which were not committed.

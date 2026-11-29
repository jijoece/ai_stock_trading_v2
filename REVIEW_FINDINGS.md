# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `intraday-gap-earnings-csv`
- Reviewed HEAD: `7a796f27fc8bc95a9bacd8b26523ead1bf8d7799`
- Subject: Record PR 45 empty-history review fix pending re-review
- Claude commits reviewed: eca6a6462064bffcca45dc489f2090c670d21a8f,d6f099d76756c84a6a3b3840f5ba232ad2d5783e,a1be9f12090a8f4dddcd327fc76ffae4cabc1598,7f1c3bdac49635abbea85a47cc13ef7730d5a66d,1123d5d9ed7d8a49fb3f742373826addd0c69b86,415107a48bcf29c7be83a0862d514e6daa486437,54e9b7a39da368cd6c40e3051f6e54f81ead7922,3b4171de7105db1d82fcf0ed37c0f245f38d68c3,7a796f27fc8bc95a9bacd8b26523ead1bf8d7799
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P1
- Finding count: 0
- Fix commit: 604e9f5

## Findings

### [P1] Investigate: malformed FMP histories can still silently narrow the requested universe

Commit: eca6a6462064bffcca45dc489f2090c670d21a8f

Location: src/trading_research/evidence_providers/earnings_export.py:200-213, 413-420

Concern: Verify whether a non-empty FMP list containing no structurally valid earnings rows should count as complete raw data. Current HEAD can save such a response, report the fetch as complete, and then silently exclude that symbol during the build.

Evidence: `fetch_fmp_earnings()` validates only that the response is a non-empty list before writing a current raw file. It does not validate that any element has the requested symbol, a valid report date, or usable earnings fields. During `build_earnings_rows()`, wrong-symbol or invalid-date elements are merely counted as `malformed_row`. Unlike empty histories, a file whose entire history is malformed is not included in the completeness gate. Consequently, one valid symbol plus one symbol returning a non-empty but wholly malformed list can produce a success-status CSV containing only the valid symbol. Existing regression coverage addresses absent files and `[]`, but not coverage-free non-empty histories.

Potential impact if confirmed: A provider schema change, anomalous payload, or corrupted response could silently narrow a frozen backtest universe while fetch and build both appear successful, biasing results toward symbols whose payloads remained parseable.

Investigation and conditional remediation: First verify the concern against the current code and the FMP response contract. Only if confirmed, validate sufficient row structure before treating a fetch as current, or classify histories with no structurally usable rows as incomplete and require explicit `--accept-missing` acknowledgement. Add regression coverage proving that a requested symbol with a wholly malformed non-empty history cannot silently disappear. If FMP guarantees this payload cannot occur or another enforced mechanism already detects it, document that evidence and leave the code unchanged.

Validation: Use the fake client with two requested symbols: return one valid earnings row for the first and a non-empty list containing only a wrong-symbol or invalid-date row for the second, with SEC files for both. Confirm whether current HEAD reports the fetch complete and writes a CSV containing only the first symbol. If remediated, verify non-success status, preservation of any existing output, and deterministic recording of any explicitly accepted exclusion.

Tests or diagnostics run:

- Inspected all nine specified Claude-authored commit diffs chronologically and verified surviving behavior at reviewed HEAD `7a796f27fc8bc95a9bacd8b26523ead1bf8d7799`.
- Inspected the exporter, CLI, unit tests, strict earnings loader, relevant ADRs, current runbooks, and prior review resolutions.
- `git diff --check e7d8f05fefb0d256022384acac7c6f75de4b3d9c..7a796f27fc8bc95a9bacd8b26523ead1bf8d7799` — passed.
- `nox -s tests -- tests/unit/test_earnings_export.py` — could not start because the read-only environment had no usable temporary directory.
- No files were modified. No network, credentials, brokers, application models, schedulers, GitHub operations, or order paths were accessed.

Resolution (fix commit 604e9f5): Confirmed. `fetch_fmp_earnings()` now refuses a non-empty history with no row carrying the requested symbol and an ISO report date (`failed: no_usable_rows`, previous file kept, symbol left remaining). `build_earnings_rows()` lists any such file already saved under `symbols_with_unusable_fmp_history`, which the `INCOMPLETE_RAW_DATA` gate counts and `--accept-missing` must name. Regression tests: `test_fetch_fmp_history_without_usable_rows_is_a_failure_not_a_saved_file`, `test_cli_unusable_fmp_history_cannot_silently_narrow_the_universe`. `nox -s ci` passed (tests, paper_tests, safety_typecheck, migration_smoke).

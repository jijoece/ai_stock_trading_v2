# Code Review Findings

## Review Metadata

- Repository: `/Users/jijopaul/workspace/ai_stock_trading_v2`
- Branch: `volatile-swing-v2`
- Reviewed HEAD: `1c4a229adce1f315c55b9cfd602ef8ceb297bcf3`
- Subject: Record fixes for the volatile-swing v2 review findings
- Claude commits reviewed: 3b6827ba1544dc70a666252f0852d36d3c64bc8a,19c1db79a1c0c45c75b01b8fc5106ed9d3b12cad,1c4a229adce1f315c55b9cfd602ef8ceb297bcf3
- Review scope: INCREMENTAL
- Fix round: 1
- Trigger: local Git `post-commit`
- Review status: FIXES_APPLIED_PENDING_REVIEW
- Highest priority: P2
- Finding count: 0
- Fix commit: `988cdac8b31c5f1d8e4551a8df932993927a2886`

## Findings

### [P2] Investigate: v2 applies the raw snapshot to dollar-volume eligibility, not only the price floor

Commit: `3b6827ba1544dc70a666252f0852d36d3c64bc8a`

Location: `src/trading_research/backtesting/volatile_swing_v2.py:382-388,418-420`

Concern: Verify whether V7 intends the raw snapshot to affect only the `$10` price floor. The current v2 screen passes raw bars as `price_bars_by_symbol`, which controls both price and dollar-volume gates.

Evidence: `screen_universe()` documents `price_bars_by_symbol` as the basis for both price and dollar volume, while `raw_closes` is the V7-specific price-floor-only override. The v2 market loader stores raw snapshot bars in `price_bars`, and `_Market.screen()` passes them directly as `price_bars_by_symbol`; it never supplies `raw_closes`.

Potential impact if confirmed: Historical split/reverse-split adjustments can change the 20-session dollar-volume calculation and therefore universe membership, contaminating the pre-registered v2 selection results and their reproducibility against the stated V7 measurement rules.

Investigation and conditional remediation: Verify this against the current plan and intended price-basis contract first. If confirmed, preserve the adjusted bars for dollar-volume calculations while supplying raw closes only for the price-floor check, and add regression coverage with a split-adjusted/raw fixture. If disproved or already fixed, document the evidence and leave the code unchanged.

Validation: `git diff --check ce574b424712032804ff7e4025a738b93e475b66..1c4a229adce1f315c55b9cfd602ef8ceb297bcf3` passed. Reviewed all three commits and relevant current code/tests/docs. No tests were run because the environment is read-only and pytest would require temporary/cache writes.

Resolution (`988cdac8b31c5f1d8e4551a8df932993927a2886`): not confirmed; code unchanged. Commit `c80723f` (PR 47 review) made the screen read both dollar thresholds, the `$10` close and the 20-session dollar volume, on unadjusted bars, i.e. what each session actually traded. The `volatile_universe` "Price basis" docstring states this rule, and the v1 report, Step 7 and forward candidates follow it. V7 (plan rows 44 and 61) only fixes the look-ahead in the price floor, which the raw bars already do, and it keeps only indicators, ATR and fills on split-adjusted bars. Reading dollar volume from adjusted bars would reopen the PR 47 issue. A regression test (`test_the_v2_screen_reads_what_each_session_traded_for_the_price_floor_and_dollar_volume`) and a runbook note now pin the contract.

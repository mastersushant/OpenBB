# Advisor owner-input templates

`account_register.csv` is the shared account-register template (AC-01 #1492,
AC-02 #1493). Columns, allowed values and the loader live in
`openbb_platform/tools/portfolio_utils/portfolio_utils/import_wizard/account_register.py`
(`COLUMNS`, `parse_register`). Labels are masked: at most the last 4 digits.
The example rows are synthetic; replace them with your own and load with the
dry-run-by-default command in that module's docstring.

`manual_balances.csv` (AC-05 #1496) holds what no import covers: assets and
liabilities at other institutions, the home value, and the mortgage terms.
Each row is either a dated balance (`balance`, `balance_date`, owed amounts
positive) or full mortgage terms (`loan_amount`, `annual_rate_pct`,
`term_years`, `first_payment_date`, optional `extra_monthly`; the balance is
amortised with `portfolio_utils/mortgage_amortization.py`). A row whose label
matches a registered card is that card's statement-balance anchor: imported
card transactions roll it forward and back. Import it through the import
wizard as Owner -> "Manual balances and mortgage (CSV)"; each accepted upload
is a new owner-config version, so history uses the values in force each month.
The example rows are synthetic.

`asset_class_overrides.csv` and `asset_class_targets.csv` are the AC-10
(#1501) inputs. Import them through the import wizard as "Asset-class
overrides (CSV)" and "Asset-class targets (CSV)" (or add the same rows under
`asset_class_overrides:` / `asset_class_targets:` in `household_config.yaml`).
Asset classes are `equity`, `bonds`, `cash` and `other`. An override wins over
the fmp_cached fund data; a fund with no class anywhere shows as
`unclassified`. Targets must sum to 100; a blank `band_pp` means the default
±5 pp. Per-bucket targets and bands stay in `target_bands:` (AC-02).

The PM performance widgets (#1502, AC-11: `pm_pf_twr`, `pm_pf_bench`) compare
each bucket with a benchmark blend. Set it under `benchmarks:` in
`household_config.yaml`: entries without `dimension`/`bucket` are the household
blend; entries with both apply to that one bucket. Weights sum to 100 per
blend. Without any entry the default is SPY 60 / AGG 40 (the owner decision
between 60/40 and 70/30 is still open). Prices come read-only from the
fmp_cached `equity_historical` table (`PM_FMP_CACHE_DATABASE`).

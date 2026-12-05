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

`goals.csv` and `market_assumptions.csv` are the AC-13 (#1504) inputs. Import
them as "Goals and planned contributions (CSV)" and "Capital-market
assumptions (CSV)" (or use the `goals:` / `market_assumptions:` sections of
`household_config.yaml`). A goal is funded by its goal-pivot buckets
(`funding_buckets`, `;`-separated; default: the bucket named like the goal)
plus owner manual-balance assets (`funding_assets`, AC-05 labels, which
must already be imported). Each bucket or asset may fund only one goal, and
`target_amount` must be above 0 (leave it blank for no target). Its
projection uses its profile mix, else the household asset-class targets. The
assumption rows shown are the labelled defaults
(`portfolio_utils/pm/projection.py`, version `cma-default-2026-12`: annual,
nominal percent; correlations equity/bonds 0.2, equity/other 0.6,
bonds/other 0.2). Edit them to accept your own. Outputs are seeded Monte Carlo
projections (1,000 paths, at most 50 years), not advice. A goal with no
funding is "unfunded / unknown"; missing inputs give "cannot project" with the
reason. The example rows are synthetic.

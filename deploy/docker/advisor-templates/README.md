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

`tax_inputs.csv` (`year,field,value`) holds the AC-15 (#1506) gains budget
and the AC-16 (#1507) rebalance preferences for the year. Import it as
"Tax inputs: budget, income, payments (CSV)" (or under `tax_inputs:` in
`household_config.yaml`). Fields: `gains_budget`; `rebalance_sell_taxable`
(1 lets the preview sell taxable lots, lowest gain first; 0 or absent keeps
it to new cash and tax-advantaged accounts); `rebalance_tolerance_pp` (aim
within this many pp of target, capped at the band); `rebalance_new_cash`
(expected new money, used before any sale); `ltcg_rate` and `stcg_rate`
(percent; without them the estimated tax is unknown, never 0). The
rebalancing proposal is a preview only: nothing is ever traded.

The PM performance widgets (#1502, AC-11: `pm_pf_twr`, `pm_pf_bench`) compare
each bucket with a benchmark blend. Set it under `benchmarks:` in
`household_config.yaml`: entries without `dimension`/`bucket` are the household
blend; entries with both apply to that one bucket. Weights sum to 100 per
blend. Without any entry the default is SPY 60 / AGG 40 (the owner decision
between 60/40 and 70/30 is still open). Prices come read-only from the
fmp_cached `equity_historical` table (`PM_FMP_CACHE_DATABASE`).

`stress_scenarios.csv` holds the owner's stress shocks for AC-12 (#1503,
`pm_rk_stress`). Import it through the import wizard as "Stress scenarios
(CSV)" (or add the same rows under `stress_scenarios:` in
`household_config.yaml`). Each row is one shock of a named scenario, in
percent (-100 to 1000), on exactly one asset class (`equity`, `bonds`, `cash`,
`other`) or one symbol; a symbol shock wins over its asset class. Holdings with
no matching shock show as "not shocked", never as a 0% move. Three labelled
default scenarios (2008, 2020-03, 2022 rates) are always shown; an owner
scenario with the same name replaces a default. The example rows are
synthetic.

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

## Tax inputs (AC-14 #1505)

Synthetic templates for the owner configuration imported through Document
Import. Replace the placeholder values with your own before importing.

### An upload replaces the sections it contains

Each accepted upload replaces, as a whole, every section it contains. Rows
left out of an upload are dropped, not kept from the earlier version.

- `tax_inputs.csv` replaces **all** `tax_inputs` rows, for every year. Include
  the prior year's `filed_*` rows (for example `filed_federal_tax` and
  `filed_agi`, which the safe-harbor target needs) and each year's
  `gains_budget` row, or they disappear.
- `tax_inputs.yaml` replaces the `tax_inputs`, `tax_profiles` and
  `tax_contributions` sections. Keep every year you still need in it.

Leave a field out when you do not know it: a missing field shows as
`unknown`, never as 0. Enter 0 only when the true value is 0.

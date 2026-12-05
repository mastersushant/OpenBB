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

# Advisor owner-input templates

`account_register.csv` is the account-register template (AC-01 #1492). Columns, allowed values and the loader live in
`openbb_platform/tools/portfolio_utils/portfolio_utils/import_wizard/account_register.py`
(`COLUMNS`, `parse_register`). Labels are masked: at most the last 4 digits.
The example rows are synthetic; replace them with your own and load with the
dry-run-by-default command in that module's docstring.

`owner_config_accounts.csv` is the owner-configuration account list (AC-02
#1493). Import it through the import wizard as "Account register (CSV)"; its
columns follow the `account` kind in `import_wizard/owner_config.py`.
`household_config.yaml` and `holding_map.csv` are the other AC-02 inputs.

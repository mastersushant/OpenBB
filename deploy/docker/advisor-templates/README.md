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

`asset_class_overrides.csv` and `asset_class_targets.csv` are the AC-10
(#1501) inputs. Import them through the import wizard as "Asset-class
overrides (CSV)" and "Asset-class targets (CSV)" (or add the same rows under
`asset_class_overrides:` / `asset_class_targets:` in `household_config.yaml`).
Asset classes are `equity`, `bonds`, `cash` and `other`. An override wins over
the fmp_cached fund data; a fund with no class anywhere shows as
`unclassified`. Targets must sum to 100; a blank `band_pp` means the default
±5 pp. Per-bucket targets and bands stay in `target_bands:` (AC-02).

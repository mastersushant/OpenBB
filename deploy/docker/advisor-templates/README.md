# Advisor templates

Synthetic templates for the owner configuration imported through Document
Import. Replace the placeholder values with your own before importing.

## An upload replaces the sections it contains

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

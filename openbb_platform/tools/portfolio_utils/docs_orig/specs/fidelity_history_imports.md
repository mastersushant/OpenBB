# Fidelity history imports (import wizard, #1495 / AC-04)

Four Fidelity CSV downloads import through the document import wizard
(`portfolio_utils/import_wizard`, gateway `/import`, #1488) and feed two
advisor widgets: **Income** (`pm_pf_income`) and **Vesting Schedule**
(`adv_plan_vesting`). AC-14 (realized gains) and AC-15 (tax lots and
harvesting) read the same tables.

| Wizard document type | Fidelity download | Table(s) |
|---|---|---|
| `fidelity:activity` | Accounts History (Activity & Orders > History > Download) | `account_activity` |
| `fidelity:realized_gains` | Tax info > Realized Gain/Loss > Download | `realized_lots` |
| `fidelity:unrealized_lots` | Positions > a holding's lot details (Unrealized Gain/Loss) > Download | `open_lots` |
| `fidelity:stock_plan` | NetBenefits / Stock Plan Services: vesting schedule and/or ESPP purchase history | `equity_grants`, `equity_vests` |

The existing `fidelity:positions` and `fidelity:lots` types are unchanged
(they still publish to `Portfolio_Positions`).

## Status of the column layouts

The layouts below come from Fidelity's typical exports. **They have not yet
been checked against a real file.** Synthetic fixtures with these layouts are
in `tests/import_wizard/fixtures/fidelity_*_synthetic.csv`.

To check a real export without anyone reading its rows, the owner runs:

```bash
python -m portfolio_utils.import_wizard.fidelity_history --check-headers <file.csv> --doc-type activity
```

It prints JSON with the header line it found, which canonical columns each
header cell matched, the required columns that are missing, and the columns it
ignores. It prints **column names only**, never row values. If a required
column is missing, add the real header text to the alias tuple in
`fidelity_history.py` (`ACTIVITY_ALIASES`, `REALIZED_ALIASES`, `LOT_ALIASES`,
`VEST_ALIASES`, `ESPP_ALIASES`) and add a synthetic fixture row in that layout.

## Parsing rules (all four types)

- **Header found by name.** The parser looks in the first 50 rows for the
  first row that has every required column. Matching ignores case, extra
  spaces, a BOM, and unit suffixes such as `($)` and `(%)`. **Column order
  does not matter**: a test shuffles the columns of every fixture.
- **Preamble and footer.** Rows before the header (titles, date ranges) are
  ignored. The data ends at the first blank line, so Fidelity's disclaimer
  and its `Date downloaded ...` footer are never read as data. Rows where a
  cell is exactly `Total` (or `Subtotal`, `Grand Total`) are skipped and
  counted.
- **Values.** Leading spaces, `$`, thousands commas, `+`, `USD` and
  parentheses (a negative) are accepted. `--`, `n/a` and blank cells mean
  **unknown** and are stored as NULL, never 0. A value that cannot be read is
  flagged in the preview. When the value is required, the row will not
  publish. The validator also accepts Fidelity's bare `--` (it is not a
  formula).
- **Accounts.** When the file has an `Account Number` column (or a merged
  `Account Name / Number` column), the account becomes
  `"<Account Name> (****<last 4>)"`. This is the same label the positions
  import uses, so it joins `Account_Owner`. Single-account files have no
  account column, so the wizard's **account label** is required. Only the
  last 4 digits of the label are kept. Stock-plan grant ids are masked the
  same way. The source row shown in the preview is masked too.
- **Account type** (`account_type`) is read from the account name:
  - Roth: `tax_free`;
  - IRA, 401(k), 403(b), 457, Rollover, SEP or SIMPLE: `tax_deferred`;
  - HSA: `hsa`;
  - Individual, Joint, TOD, Brokerage, Trust or Stock Plan: `taxable`;
  - anything else: `unknown`.
- **Fingerprint.** Each row's `fingerprint` is the sha256 of its natural key
  plus its occurrence number within the file (see each table below). It is
  `UNIQUE` in every table and every insert is `INSERT IGNORE`. So:
  - overlapping exports insert only their new rows;
  - re-uploading the same file is detected twice: once as an exact duplicate
    by file hash, and again row by row as "row already published";
  - a publish retried after a crash inserts nothing twice.

## Expected columns

`*` marks a required column. Each line gives the canonical key, then the
accepted header names.

### `activity`: Accounts History

The newer multi-account layout:

```
Run Date,Account,Account Number,Action,Symbol,Description,Type,Price ($),Quantity,
Commission ($),Fees ($),Accrued Interest ($),Amount ($),Cash Balance ($),Settlement Date
```

The older single-account layout has no `Account` or `Account Number`
columns, uses `Security Description` and `Security Type`, and puts
`Quantity` before `Price`. Both layouts are accepted.

- `run_date`* (Run Date, Date, Trade Date) → `trade_date`
- `action`* (Action) → `action_text` as exported, and the normalized `action`
- `amount`* (Amount) → `amount`, signed as exported (credits +, debits -)
- `symbol`, `description` (Description, Security Description), `quantity`
  (signed: sells are negative), `price`, `commission`, `fees`,
  `accrued_interest`, `settle_date` (Settlement Date)
- `account_name` (Account) and `account_number` (Account Number), when
  present
- `Type` (Cash/Margin) and `Cash Balance` are ignored.

The normalized `action` is set by the first matching rule, in this order:

1. `reinvestment`
2. `cap_gain_dist` (LONG-TERM or SHORT-TERM CAP GAIN)
3. `tax_withheld` (FOREIGN TAX PAID, withholding)
4. `dividend`
5. `interest`
6. `buy` (YOU BOUGHT)
7. `sell` (YOU SOLD)
8. `contribution`
9. `distribution`
10. `fee`
11. `transfer` (EFT, wire, journal, check, rollover, deposit)
12. `other`: no rule matched. These rows are flagged in the preview and
    still imported.

### `realized_gains`: Realized Gain/Loss

```
Account Name,Account Number,Symbol(CUSIP),Security Description,Quantity,Date Acquired,Date Sold,
Proceeds,Cost Basis,Short Term Gain/Loss,Long Term Gain/Loss,Wash Sale Loss Disallowed
```

- `symbol`* (Symbol(CUSIP), Symbol): `AAPL(037833100)` is split into
  `symbol` and `cusip`.
- `quantity`*, `date_sold`* (Date Sold, Closing Date) and `proceeds`* are
  required.
- `cost_basis`* (Cost Basis) is required as a column. A blank value means
  "not provided by the broker": the basis is stored as NULL and the row is
  flagged.
- `date_acquired` (Date Acquired): `VARIOUS` becomes NULL.
- `gain` (Total Gain/Loss, Gain/Loss). Otherwise it is short-term plus
  long-term (Short Term / Long Term Gain/Loss). Otherwise it is proceeds
  minus basis, which is flagged.
- `term` (Term, Holding Period). Otherwise it comes from whichever of the
  short-term and long-term columns is non-zero. Otherwise it comes from the
  dates: **long term only when held more than one year**, so a sale on the
  anniversary is still short term. If none of these work, `''` (unknown).
- `wash` (Wash Sale Loss Disallowed, Disallowed Loss). A blank cell or a
  missing column gives NULL (not reported). A reported `0.00` gives 0.

### `unrealized_lots`: Unrealized Gain/Loss by lot

```
Account Number,Account Name,Symbol,Description,Date Acquired,Term,Quantity,
Cost Basis Per Share,Cost Basis Total,Current Value,Total Gain/Loss Dollar
```

- `symbol`*, `date_acquired`* (Date Acquired, Acquired) and `quantity`* are
  required.
- At least one of `cost_basis` (Cost Basis Total, Total Cost Basis, Cost
  Basis) or `cost_per_share` (Cost Basis Per Share, Average Cost Basis) is
  required.
- `current_value`, `unrealized_gain` (Total Gain/Loss Dollar, Gain/Loss) and
  `term` are optional. If the total basis is missing, it is computed as
  quantity times cost per share (flagged). If the gain is missing, it is
  current value minus basis.
- `snapshot_date` comes from the footer's `Date downloaded MMM-DD-YYYY`.
  Otherwise the wizard's as-of date is used. Without either, the file is
  quarantined.
- `Pending Activity` rows are skipped.

### `stock_plan`: NetBenefits / Stock Plan Services

One file may hold either section or both. Each section has its own header,
and a blank line ends a section. An account label (for example
`Stock Plan 1234`) is required.

The RSU, PSU or option vesting section:

```
Grant Date,Grant ID,Grant Type,Symbol,Granted Quantity,Vest Date,Vest Quantity,Status
```

- `vest_date`* (Vest Date, Vesting Date, Release Date) and `vest_qty`*
  (Vest Quantity, Shares Vesting) are required.
- The section also needs `grant_date` or `grant_id` (Grant ID, Grant
  Number, Award ID).
- `plan_type` (Grant Type, Award Type): `Restricted Stock Unit` → RSU, and
  PSU, NQSO, ISO and RSA are recognized. A blank value means RSU.
- `symbol`, `granted` (Granted Quantity), `status` (Status) and `fmv` (Vest
  FMV, Release Price) are optional.

The ESPP purchase section, parsed with `load_espp_plan.parse_row`:

```
Offering Period,Purchase Date,FMV at offering Start Date,FMV at Purchase Date,Purchase Price,
Purchase Quantity,Purchase Value,Qualified Disposition Date,Purchase Deposit To,Symbol
```

- `Offering Period`* (`MM/DD/YYYY - MM/DD/YYYY`) and `Purchase Date`* are
  required.
- Each offering becomes one ESPP "grant".
- A row with a blank purchase date and a blank quantity is an **upcoming
  purchase**:
  - the event date is the offering end;
  - the quantity is NULL (unknown);
  - the status is `scheduled`.
- `load_espp_plan`'s default symbol (MSFT) is never used. Without a
  `Symbol` column, the symbol is blank and the widget shows the value as
  unknown.

## Tables (DDL: `migrate_fidelity_history.py`, dry run by default)

```bash
python -m portfolio_utils.import_wizard.migrate_fidelity_history --database <db>          # prints DDL
python -m portfolio_utils.import_wizard.migrate_fidelity_history --database <db> --apply  # owner only
```

The script only creates tables (`CREATE TABLE IF NOT EXISTS`) and never
alters or drops anything. Every table also has these columns:

- `institution`;
- `fingerprint` (`UNIQUE`);
- `source_file_sha256`, `source_line` and `import_receipt_id`, which link to
  the evidence store's original file and its receipt;
- `importer`, `importer_version` and `created_at`.

The sandbox target has the same tables in SQLite, with amounts stored as
exact decimal strings.

| Table | Natural key (in the fingerprint) | Notes |
|---|---|---|
| `account_activity` | account, trade_date, action text, symbol, quantity, amount | `action` normalized; `amount` signed; NULL = not given |
| `realized_lots` | account, symbol, cusip, date_acquired, date_sold, quantity, proceeds, cost_basis | `term` ST/LT/''; `wash_disallowed` NULL = not reported |
| `open_lots` | snapshot_date, account, symbol, date_acquired, quantity, cost_basis | one snapshot per download |
| `equity_grants` | account, plan_type, grant id (or grant date), symbol | `grant_ref` masked; ESPP: one row per offering |
| `equity_vests` | grant, event_type, event_date, quantity, status | append-only; see "updated schedules" |

**Updated schedules.** When a schedule is re-exported, only the events whose
quantity or status changed are new rows. Unchanged events are duplicates by
fingerprint. Readers take the newest import of each
`(grant_fingerprint, event_type, event_date)` and sum the rows of that one
import (several tranches on one date). An event re-exported as `Forfeited`
or `Cancelled` therefore drops out.

## Widgets (import-wizard backend, token-gated)

Every route below is behind the wizard's bearer-token gate:

- no token, or a wrong token: 403;
- no token configured on the server: 503 "token not configured" (blocked).

Both widgets take the header's `owner`, `account` and `snapshot_date`
(as-of) parameters. The owner is mapped to accounts through `Account_Owner`.

- `GET /advisor/income/monthly` (`pm_pf_income`, chart). It shows 12 months
  of income ending at the as-of month:
  - **Income** = dividends + interest + capital-gain distributions.
    Reinvestments, foreign tax, buys, sells, transfers and contributions are
    excluded.
  - There is one series per account type. With `group_by=account`
    (Portfolio Manager's Group-by), there is one series per masked account.
  - Months between the first and last imported history date count as
    covered. A covered month with no income is a real **0**. A month outside
    the history is a **gap** (unknown).
  - `layout.meta` carries `status`, `monthly_totals`, `by_group`,
    `coverage` and `unknown_months` for the AI sidebar. The `status` is one
    of:
    - `ok`;
    - `zero`;
    - `stale`: the history ends more than 35 days before the as-of date;
    - `unknown`;
    - `unavailable`.
- `GET /advisor/equity_comp/vesting` (`adv_plan_vesting`, table). It lists
  vests and ESPP purchases in the 2 years after the as-of date, with these
  columns:
  - date, event, plan, symbol and shares (shares may be unknown);
  - last close and its date, taken from the newest `Portfolio_Positions`
    snapshot on or before the as-of date;
  - estimated value;
  - `value_status`: `estimated at last close`, `stale price (date)` (the
    price is more than 7 days old), `price unavailable` or `shares unknown`.

  With no rows to show, it returns one status row:
  - `unknown`: nothing is imported, or no account is mapped to the owner;
  - `none upcoming`: the imported schedule has no future events;
  - `unavailable`: the tables are missing (the migration has not run) or
    the target is down.
- `GET /options/owners` and `GET /options/accounts`: the parameter choices
  (masked labels only).

## For AC-15 (tax lots and harvesting) and AC-14 / AC-11

- **Open lots now:** the newest `open_lots.snapshot_date` on or before the
  as-of date, per account (`idx_open_lots_snapshot_account`). Harvest
  candidates are rows with `unrealized_gain < 0`. Use `term` to split
  short-term from long-term. Lots with NULL `cost_basis` cannot be
  harvested and must not be treated as 0.
- **Wash-sale look-back and look-forward:** a sale at a loss on date D in
  symbol S is a wash sale when there are buys of S between D-30 and D+30 in
  **any** account of the household, IRAs included. Those buys are
  `account_activity` rows with `action IN ('buy','reinvestment')`, found
  with `idx_activity_symbol_date`. Substantially identical securities need
  a mapping that AC-15 adds; these tables do not have one.
- **Realized gains YTD (AC-14):** `realized_lots` where `date_sold` is in the
  year, summed by `term`. `wash_disallowed` adds back disallowed losses.
- **Cash flows (AC-11):** `account_activity` rows with an `action` in
  `contribution`, `distribution` or `transfer`, plus the income actions.

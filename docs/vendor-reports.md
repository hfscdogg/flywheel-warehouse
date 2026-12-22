# Vendor reports → the warehouse

Monitoring vendors bill per account and expose no API for the account list.
Security Central runs Manitou; its reports come out of the SCAN portal or
arrive by email. So the data gets in as files, and this is how a file becomes
a warehouse table without anyone opening a terminal.

## Three vendors, three different services

Worth stating plainly, because the audit output invites the wrong conclusion:

| Vendor | Sells | Bills per |
|--------|-------|-----------|
| **Security Central** | security monitoring (central station) | account |
| **Alarm.com** | interactive services for smart home | account |
| **Parasol** | 24/7 remote support | account |

They are wholly separate products. One property can be on all three, and we
pay all three for it — that is normal, not a double-bill. So the audit never
dedupes across vendors: the same address appearing three times is three real
monthly costs, and each is audited against billing on its own. A leak is a
(vendor, account) pair with no live subscription, never an address.

## Since 2026-11-04 nobody has to upload anything

The subscription audit (`marts.kpi_subscription_audit`) now reads:

| Vendor | Source | Arrives |
|--------|--------|---------|
| Security Central | the monthly statement (`stg_vendor__securitycentral_statement`) | emailed on the 25th, saved to Drive by the Apps Script |
| Alarm.com | the Partner API (`stg_alarmdotcom__customers`) | nightly |
| Parasol | the monthly invoice (`stg_vendor__parasol_accounts`) | upload, or emailed and saved to Drive |

The Security Central Customer Count, All Accounts and Customer System
Recurring reports and the two Alarm.com dealer-site exports below are no
longer needed and no longer freshness-checked. The drop folders still work if
one is uploaded. The last All Accounts roster is still read, as history, for
what the statement does not print (ZIP, contract number, start date, phone);
upload a fresh one only if many new Security Central accounts show
BILLED_NO_MATCH for want of a ZIP.

## The vendor reports

| Report | Carries | How often | Why we need it |
|--------|---------|-----------|----------------|
| **Customer Count** | contract, subscriber, status, start date | **weekly, scheduled** — Security Central emails it | the audit's live status: who is still active at the central station |
| **All Accounts** | the above **plus street address** and account type | on request (SCAN export, not schedulable) | the address, which is the only way to match an account to a Zoho Billing customer |

**Security Central — the monthly statement** (.pdf, emailed on the 25th to
accounting@ and ap@, subject "Statement EMail"). Arrives on its own, which
none of the reports above do, and it is a roster: one line per billed
account and service, with the account holder, street, Security Central
account number and amount, in three sections: activations since the last
statement (prorated), disconnects (credited, no account number printed) and
next month's recurring charges. No city or ZIP, so it does not replace the
All Accounts roster for address matching; the account number does match
Alarm.com's CS account exactly.

It reaches the warehouse with nobody touching it. An Apps Script in Henry's
Gmail ([`scripts/apps-script/save-vendor-documents.gs`](../scripts/apps-script/save-vendor-documents.gs))
saves the PDF daily into the Drive folder "Security Central Statements
(warehouse)", shared Viewer with `ingest-vendor`; the warehouse never reads a
mailbox. `pipelines/scstatement/` reads the folder nightly into
`staging.stg_vendor__securitycentral_statement`. A statement whose lines do
not add up to its own section totals, summary counts and amount due lands
nothing and fails the run. The October 2026 statement: 522 lines, $2,546.60,
reconciled to the cent.

**Parasol's invoice arrives by email too** (from accounting@getparasol.com
to ap@, "Parasol's <Month> monthly invoice for: Livewire"), so the same Apps
Script saves it to the Drive folder "Parasol Invoices (warehouse)", and
`pipelines/drivedrop/` lands it in exactly the table a bucket upload of
`parasol/invoice/` does. `DRIVE_DROPS` in `client.env` ties each Drive folder
to a report format; another emailed report joins by adding a rule to the
script and an entry there. Uploading to the bucket still works.

**Alarm.com — "Custom List"** (dealer site → export → .csv). Carries a full
address on every row and, on most rows, Security Central's own account
number (`CS Account Prefix` + `CS Account Number`, e.g. `A1651-1047`). That
is an exact key between two vendors and is worth more than any address
heuristic.

**Parasol — the monthly invoice** (.pdf). Parasol provides no roster, but
every invoice line item *is* an account: name, address, service tier, and
the rate for that specific property. It is the only vendor that tells us
what each account costs, so a Parasol leak carries its own dollar figure.
Parsing an invoice is not elegant; ask Parasol for a CSV or portal export
and retire this when one exists.

**Since October 2026 Parasol bills through 1Plan** (portal.1plan.net), and
the invoice is a new document: a SERVICE DETAIL section per tier with each
account's client, location, service address, OVRC account and amount, and
the tier's count, rate and subtotal. `tabular.parse_parasol_1plan` reads it
and reconciles every tier against those printed counts and subtotals; any
difference raises, so a misread invoice lands nothing. The OVRC line is the
old invoice's "Last, First | label", so an account keeps the key it had
before the change. The October invoice (IN2129859) parses to 283 accounts,
179 Enhanced and 104 Essential, $5,928.17, matching both subtotals. 1Plan's
monthly email may come from a different sender than accounting@getparasol.com:
if the Apps Script stops saving it, add the new sender to its Parasol rule.

**December 2026 added two layouts**, both now read: accounts whose OVRC line
has no "| label", and a separate small invoice for a plan bought on its own
("1 x 15.00", with a coverage period where the OVRC account would be). A file
the parser refuses is recorded with its reason in `raw_vendor.drivedrop_files`
and fails the run, and the files after it still load.

## When a statement does not arrive

The same Apps Script checks every morning at about 6, after it has saved
whatever came in. Saving searches all mail **including Trash and Spam**; the
November 2026 statement was missed because the emailed copy had been deleted
and a plain Gmail search skips Trash.

| | Security Central statement | Parasol invoice |
|---|---|---|
| Due | the 25th | the 10th, once the card is charged |
| Vendor is asked from | 7 days later | 10 days later (a declined card is retried on days 3 and 7) |
| Asked at | accounting@security-central.com | accounting@getparasol.com |

A vendor is written to only when the document is in none of these places: the
mail, the Drive folder, the accounting team's own copies in Drive, the
warehouse. The Livewire COO is copied and replies go to ap@. It goes out on workdays,
again after 10 days, and three times at most.

Everything else is ours to fix and goes to the script's owner, once per
problem, never to the vendor: a file saved to Drive that the warehouse has not
loaded in 3 days, an email from the vendor with a PDF no rule recognised, a
copy only the accounting team has, a declined card, or three requests with no
answer. If the warehouse does not answer, no vendor is written to that day.

Not covered: Alarm.com, which comes by API, and Security Central's Recurring
report, which is no longer needed.

**Turning it on.** Paste the script over the installed copy, add the BigQuery
advanced service (Services +), run `checkVendorDocuments` once and approve the
access it asks for. Vendor emails then go to the owner only, marked as
samples, until someone runs `goLive()`. `pause()` goes back to samples. It
runs on Google's side and calls no paid service; its two small warehouse
queries a day are within BigQuery's free allowance.

### What each account costs

All three vendors bill per account, and each publishes its prices in a
separate report from the roster — so a leak is priced only once its vendor's
billing file has been dropped in. Each vendor bills one account as several
lines and the audit sums them: Security Central as monitoring plus any
scheduled tests, Alarm.com as a base fee plus a row per add-on switched on
(1 to 31 rows, median 7), Parasol as a single invoice line.

Two of those numbers are easy to get wrong and are worth stating plainly:

- **An Alarm.com row is a charge, not an account.** Reading one row as the
  account's price understates the bill by roughly eight times.
- **Security Central's "Monthly Amount" is already monthly** on quarterly and
  yearly resources too — a yearly one prints `4.58333`, being $55 a year over
  12. Dividing by the frequency again prices the account at 38 cents.

Neither Security Central report is sufficient alone. The audit joins them on contract number and takes
status from the weekly file and address from the roster, so a fresh weekly
report re-audits everyone against addresses captured whenever the last roster
was pulled. See [`sql/marts/kpi_subscription_audit.sql`](../sql/marts/kpi_subscription_audit.sql).

## The drop bucket

A Cloud Storage bucket in the client's project with one folder per report.
Anyone granted access drags the file into the right folder in a browser; the
`ingest-vendordrop` workflow picks it up on the next run (06:50 UTC, before
the 09:15 transform), lands it in `raw_vendor`, and moves the file to
`processed/` so nothing loads twice.

```
gs://livewire-dw-vendor-drops/
  securitycentral/allaccounts/      ← the SCAN "All Accounts" export (.xlsx)
  securitycentral/customercount/    ← the weekly emailed report (.CSV)
  securitycentral/recurring/        ← "Customer System Recurring" (.pdf)
  alarmdotcom/customerlist/         ← dealer-site "Custom List" export (.csv)
  alarmdotcom/billing/              ← dealer-site billing export (.csv)
  parasol/invoice/                  ← the monthly invoice (.pdf)
  processed/                        ← where the pipeline files them afterwards
```

An empty drop folder means this week's report has not arrived yet — that is
the whole status display.

### One-time setup (owner)

```sh
./scripts/09-vendor-drop.sh livewire
```

Creates the bucket, grants `ingest-vendor` read/archive on it, and prints the
console URL. Then set the repo variable so the workflow finds it:

```sh
gh variable set VENDOR_DROP_BUCKET --repo hfscdogg/flywheel-warehouse \
  --body 'livewire-dw-vendor-drops'
```

(Optional — the pipeline defaults to `<project-id>-vendor-drops`.)

### Giving an employee the job (owner)

```sh
./scripts/09-vendor-drop.sh livewire grant amy@getlivewire.com
```

`objectCreator` + `objectViewer` **on this bucket only**: they can add files
and see what they added. No BigQuery, no other bucket, nothing else in the
project. Revoke by removing those two bindings on the bucket.

### What the employee does

> **Weekly.** Security Central emails a **Customer Count** report. Save the
> attachment, open
> https://console.cloud.google.com/storage/browser/livewire-dw-vendor-drops,
> click into `securitycentral/customercount/`, and drop the file in.
>
> **Monthly.** Parasol emails an invoice — drop the PDF into
> `parasol/invoice/`. Same thing, different folder.
>
> **Monthly.** Two billing files, so the warehouse knows what each account
> costs. Security Central's **Customer System Recurring** report goes in
> `securitycentral/recurring/`, and the Alarm.com dealer-site billing export
> goes in `alarmdotcom/billing/`.
>
> That's the whole job. Each file disappears from its folder within a day
> once the warehouse has read it.
>
> Upload the attachment exactly as the vendor sent it; don't open and re-save
> it first. A file the warehouse can't read a single record from (a report
> re-saved as .rtf, say) moves to `rejected/` instead of `processed/`, and the
> run fails and opens an issue saying why. So does a file over 25 MB, unread;
> set the `VENDOR_DROP_MAX_MB` repository variable if a real export needs more.

The file name doesn't matter; the folder does. Re-uploading the same file is
harmless (landing tables are append-only and staging keeps the latest row per
record), so when in doubt, upload it.

### Refreshing the roster

The All Accounts export isn't schedulable, so ask Security Central for one
when addresses go stale — quarterly is plenty, or whenever
`kpi_subscription_audit` shows a run of `BILLED_NO_ROSTER` findings (accounts
in the weekly feed that the roster has never seen). Drop it in
`securitycentral/allaccounts/` the same way.

## The command-line path (still supported)

`scripts/08-vendor-roster.sh` loads an All Accounts export straight from a
laptop, bypassing the bucket:

```sh
./scripts/08-vendor-roster.sh livewire securitycentral ~/Downloads/AllAccounts.xlsx
```

It lands the same rows in the same table (`raw_vendor.securitycentral_accounts`)
with the same `_source_id`, so the two paths are interchangeable — use
whichever is at hand.

## Adding another vendor report

Report formats are declared, not sniffed, in
[`pipelines/lib/tabular.py`](../pipelines/lib/tabular.py):

```python
"securitycentral/customercount": {
    "columns": ["CONTRACT", "SUBSCRIBER", "STATUS", "STARTED"],
    "id_column": "CONTRACT",
    "table": "securitycentral_status",
    "require": {"STARTED": r"^\d{1,2}/\d{1,2}/\d{4}$"},
},
```

- `columns: None` means the file's first row is the header; a list means it
  has none and these name the columns in order.
- `require` is what separates real records from the trailing summary row
  these reports end with. The Customer Count summary is `0,1,520,67` — the
  right shape for a record, so only "the date column must look like a date"
  catches it. Skipping `require` on a report that has one silently loads a
  fake customer.
- `table` is the `raw_vendor` landing table, which is also what
  `sql/staging/stg_vendor__<table>.sql` reads.
- `pdf_probe` marks a PDF format and names a string that must appear in the
  extracted text; `pipelines/lib/pdftext.py` uses it to find the font's code
  offset instead of hard-coding one, so a re-subsetted font self-corrects and
  a genuinely different document fails loudly.
- `clean` unwraps a column an exporter dressed up for Excel (`="1047"`, a
  `=HYPERLINK()` formula); `derive` builds a column from two others, which is
  how Alarm.com's cross-vendor `SC_ACCOUNT` key is assembled.

Add the key to `DROP_PREFIXES` in `scripts/09-vendor-drop.sh`, re-run it to
create the folder, add a case to `pipelines/tests/test_tabular.py`, and write
the staging model. No pipeline code changes.

# sql/marts/ — Phase 3 (KPI marts)

One table per KPI family, `kpi_<domain>.sql`, shaped for direct agent
consumption: pre-aggregated, documented columns, no joins required to answer
the KPI question. `marts` is the **only** dataset `hermes-reader` can see —
keep anything not meant for agents out of it. (`_flywheel_canary` also lives
here, created by `scripts/01-datasets.sh`.)

Built by [`scripts/06-transform.sh`](../../scripts/06-transform.sh) after
staging; the `transform` workflow runs daily at 09:15 UTC.

## Descriptions are the agent's documentation

`hermes-mcp` serves BigQuery's table and column descriptions to the agent —
`list_kpi_tables` returns the table description, `get_table_schema` the
column ones — and nothing else. Whatever is not in a description, Hermes does
not know. The `--` comments in the SQL are for people; the agent never sees
them.

So every mart carries both, **in its own SQL file**:

```sql
CREATE OR REPLACE TABLE marts.kpi_x
OPTIONS (description = """
What the table is, its grain, and what NOT to do with it.
""")
AS
WITH ...;

ALTER TABLE marts.kpi_x ALTER COLUMN finding
  SET OPTIONS (description = "What to do about this account ... BILLED_NO_SUBSCRIPTION: ... this is the leak. ...");
```

Write them for the agent, not the engineer: state the grain, name the traps
(a Parasol-only cost column, a customer-level figure that double-counts per
project, a one-row snapshot with no history), and say which sibling table
answers the neighbouring question. The table description is what the agent
reads first, so it carries the most weight.

Two guards keep this honest, and both cover `staging` as well as `marts`
since a wide-scope agent reads both. `pipelines/tests/test_sql_marts_described.py`
extracts every output column of every model's final `SELECT` and fails CI if
one has no `ALTER COLUMN` description; `06-transform.sh` runs
`sql/checks/described.sql` after the build and fails the run if BigQuery
reports any table or column in either dataset without one. Renaming a column
without updating its `ALTER` fails in both places, loudly. Descriptions must
not mention `staging.<table>` — the transform reads a mart's inputs by
grepping for that, and prose would turn into a dependency.

## kpi_sales_pipeline — monthly sales funnel (Zoho CRM)

One row per calendar month, first CRM activity through three months ahead.
Leads/deals created, won/lost counts and amounts, `win_rate_pct`,
`median_days_to_win` (deal creation → won close), and forward-looking
`open_deals_closing`/`open_amount_closing`/`open_expected_closing` (open
deals by expected close month; `open_expected_closing` is Zoho's
probability-weighted Expected Revenue, the dashboard's pipeline measure).
Feeds the `sales_pipeline_velocity` goal card.

## kpi_sales_weekly — weekly sales scoreboard (Zoho CRM)

The same funnel as `kpi_sales_pipeline` at week grain, for "how much did we
sell last week" and "what was our close rate" questions. Weeks are
Sunday→Saturday, keyed by `week_ending` (the Saturday), matching the Zoho
Analytics convention — its Date Dimension query tables filter `Weekday = 7`
— so "last week" means the same span it means in the dashboard. Carries
leads/deals created, won/lost counts and amounts, `close_rate_pct`, and
`won_amount_trailing_4w`. Won revenue is deal `Amount` at close, the
dashboard's measure.

## kpi_marketing_attribution — deal outcomes by channel (Zoho CRM)

One row per (`week_ending`, `marketing_channel`), same Saturday-ending weeks
as `kpi_sales_weekly`. Channel is the CRM's own "Marketing Channel" field on
deals — sales-team attribution, no web analytics involved.
`is_marketing_sourced` marks the channels the dashboard's "Marketing
Pipeline Amount" formula counts (Google Ads/LSA/organic/GBP, Houzz,
email/newsletter, website inquiry, direct), so "what did marketing bring in"
means the same thing here as in Zoho. Deals with no channel set appear as
`(unset)` — a high share there means CRM data entry, not a data bug.

## kpi_crm_phone_index — CRM phone numbers as match keys (Zoho CRM)

One row per (`phone_key`, `record_type`, `record_id`): every lead phone,
contact phone and mobile, and account phone, hashed with
`SHA256('flywheel-phone:' || ten_digits)`, with the record's creation date and
its deals. The kitchen's weekly brief hashes each CallRail caller the same way
to say which first-time callers became CRM records, which were already
customers and which never reached the CRM, and later which turned into deals,
with no one tagging calls. `records_sharing_phone` flags household and shared
office numbers. The key is reversible by brute force, so this is personal
data like the rest of the CRM. `pipelines/tests/test_sql_crm_phone_index.py`
pins the normalisation the kitchen mirrors.

## kpi_paid_media — Google Ads spend per campaign per day (Google Ads)

One row per (date, campaign): cost in USD, clicks, impressions,
interactions, and Google Ads' own conversions, with the campaign's name,
type and current status. Conversions are Google's count, not CRM leads.
Cost per deal needs the caveat the table description carries: the CRM's
Marketing Channel records most paid-search leads as Website inquiry, not
Google Ads (paid), so compare spend with the Marketing & website group in
`kpi_deal_attribution` and GA4's Paid Search sessions in
`kpi_website_traffic`.

## kpi_project_job_costing — sold vs. actual per project (D-Tools v2 + Zoho CRM)

One row per D-Tools project: sold price, cost and margin from its proposal;
actual equipment cost from the purchase-order lines tagged to it; and, from
Zoho CRM, hours sold (`FO_Hours_Sold`) against hours worked (man-hours on
the deal's install and finish-out meetings marked Ready to Bill or
Complete, as Zoho's Actual vs Billed Hours report counts them).

The Zoho half rides on one hand-typed key: a deal's estimate number must
equal the proposal's quote number. On 2026-10-03 only 550 of 1,733 deals
closed since 2025 carried one, so `zoho_link` says, per project, whether it
linked and if not why. Never fill the gap by matching names.

## kpi_project_margin — per-project margin (D-Tools + QBO)

One row per D-Tools project: quoted price (no cost: the v1 endpoint carries
none; see `kpi_project_job_costing`), plus invoiced-to-date,
collected-to-date, and AR balance from QBO. The QBO figures are matched on
normalized client name ↔ customer display name (the systems share no key)
and are **customer-level**: `customer_project_count > 1` means they're
shared across that customer's projects. `qbo_matched = FALSE` rows need a
name fixed on one side.

## kpi_subscription_audit — vendor accounts vs. what customers pay for

One row per (vendor, account) across Security Central, Alarm.com and Parasol, matched
to Zoho Billing on house number + street name + ZIP — by way of Zoho CRM, because Billing
knows who subscribes but not where they live. Its list endpoint returns no
address (0 of 34,248 rows) and its customers carry no CRM reference, so the
chain is address → CRM account → Billing customer, bridged on account name.
`match_via` says which path answered. Alarm.com has a third: its export
carries Security Central's account number on 502 of 597 rows, so a row whose
own address reaches nobody can borrow the match of the Security Central
account it is provably the same property as (`sc_account`). Measured at 15
accounts — the exact key helps less than it sounds like it should, because
most unmatched Alarm.com rows have a Security Central twin that is unmatched
too. The address key is the shared bottleneck, not an Alarm.com weakness. Measured 2026-08-30: 73% of unmatched
vendor accounts reach a CRM account by address, 94% of those reach Billing by
name — roughly 357 of 522 end to end.

**Check `name_overlaps` before acting on any row.** The address key is a
heuristic, not an identifier. Its first version keyed on house number and ZIP
alone and matched four of six sampled accounts to a completely different
household — a 5-digit ZIP covers thousands of homes. The key now includes the
street name with its suffix stripped, and `name_overlaps` reports whether the
vendor's subscriber name shares a word with the matched customer's. FALSE
there means verify by hand; it is the difference between finding a leak and
cancelling a paying customer's alarm monitoring.

**Do not dedupe across vendors.** Monitoring, interactive smart-home services
and remote support are three separate products from three separate companies;
one property on all three is three real monthly costs, not one billed thrice.
The grain is the (vendor, account) pair for that reason.

Exists to find the leak: an account still **active at the central station**
whose customer is **paying nobody for it** — a monthly vendor cost with no
revenue behind it anywhere. Zoho Billing alone is not the answer to that. A
check payer lands only in QuickBooks, Security Central bills a few customers
direct, and Zoho grows duplicate profiles where the subscription sits on the
twin the account did not match. Until 2026-09-17 `finding` asked Zoho Billing
alone and was wrong on 162 of the 227 rows it flagged, so any figure like
227, 229 or $31,752 is the old definition and not comparable.

`finding` says **what to do**, one action per value:

| finding | meaning | action |
|---|---|---|
| `OK` | active at the vendor, live subscription on the matched profile | nothing |
| `PAID_OUTSIDE_BILLING` | paying, but not via a Billing subscription: invoiced for monitoring in QuickBooks (`qbo_monitoring_revenue`) or billed direct by the vendor (`direct_billed`) | nothing owed; bring into Billing if wanted |
| `BILLED_DUPLICATE_PROFILE` | subscribed on a *second* Zoho Billing profile this account did not match (`billing_duplicate_profile`) | merge the two profiles in Zoho; a name match, so check addresses first |
| `BILLED_NO_SUBSCRIPTION` | vendor bills us, customer matched, no source anywhere shows them paying | **investigate — this is the leak** |
| `BILLED_NO_MATCH` | no billing customer could be matched | unknown, not a proven leak |
| `BILLED_NO_ROSTER` | active in this week's feed but absent from the roster, so no address to match | ask for a fresh roster before judging |
| `DEACTIVATED` | not active at the vendor | nothing |

Two orderings are deliberate and tested: a live subscription is asked first,
so an `OK` row can never be relabelled by a namesake elsewhere; and the
duplicate profile outranks the revenue evidence, because both mean "not a
leak" but only one names a fix. `BILLED_NO_SUBSCRIPTION` is the `ELSE`, so a
fourth source of evidence added above it narrows the leak automatically. The
evidence stays in its own columns beside the verdict, so a finding can be
checked rather than trusted. Measured 2026-09-18: 51 accounts across 37
households, $665.98 a month, $7,991.76 a year — an upper bound, since 25 of
the 51 reached no QuickBooks customer.

A high `BILLED_NO_MATCH` share is a broken join, not a finding: if nearly
every active account lands there while `OK` is empty, the billing side has no
addresses to match against and nobody should be cancelled on the strength of
it. Sanity check before acting — Livewire's 1,402 live subscriptions should
produce hundreds of `OK` rows.

Alarm.com comes from the dealer-site **Custom List export**
(`status_source = 'export'`), not the Partner API — the export landed first
and is the better feed: an address on every row, plus Security Central's own
account number on 502 of 597 rows. That is an **exact cross-vendor key**,
which the address match only approximates; it is also the value worth
storing on the CRM record if this is ever made permanent.

Parasol's monthly **invoice is the roster** (`status_source = 'invoice'`):
every line item is a billed property, so every account is active by
construction, and every row carries `vendor_monthly_cost` — the rate for
that specific account. A Parasol finding therefore comes with its own price
tag rather than an estimate. `vendor_monthly_cost` is NULL for the other
vendors, which means they do not tell us, not that the account is free.

Status comes from the **weekly** Customer Count feed and addresses from the
**occasional** All Accounts roster, joined on contract number, so the audit
re-runs against current status every week without a fresh roster;
`status_source` and `status_as_of` say which feed answered and when. Both
arrive as uploaded files — [docs/vendor-reports.md](../../docs/vendor-reports.md).

## kpi_dtools_receivables — collections worklist (D-Tools + QBO)

One row per D-Tools invoice that D-Tools still shows unpaid. Payment
requests (deposits, progress payments, change orders) go out from D-Tools;
QuickBooks holds the revenue invoices they are later applied to, and a
deposit for future work is a QuickBooks payment with no invoice. Neither
system alone says what is owed, so each row carries `next_step`: `collect`,
`not_sent` (still a draft) or `check_quickbooks` (a QuickBooks payment for
the exact amount exists, so D-Tools is probably just out of date).

The QuickBooks link is by exact amount only, never by name, and is a hint
for a person to confirm. It misses split and combined payments, so
`collect` rows can still be paid, most often the old ones: read `age_days`
and `project_stage` before chasing. `kpi_cash` remains the QuickBooks AR
snapshot; the two are not additive.

## kpi_cash — cash position snapshot (QBO)

Single row as of build time: AR total and aging buckets (current, 1–30,
31–60, 61–90, 90+ days past due; no due date counts as current), AP total
and overdue, unapplied vendor credits and net AP (bills less credits, the
figure QuickBooks' balance sheet shows), and invoiced/collected flows over
the trailing 30/90 days. Records deleted in QuickBooks are excluded (see
`staging.stg_qbo__deleted`).
Balances are current-state in QBO, so the table is rebuilt, not accumulated.

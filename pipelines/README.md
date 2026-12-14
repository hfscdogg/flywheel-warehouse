# pipelines/ — Phase 2 (ingestion)

Scheduled pulls from Zoho CRM, Zoho Billing, D-Tools Cloud, Alarm.com, iSolved,
and QuickBooks Online into the `raw_*` datasets, plus one file-based source
(`vendordrop`). One GitHub Actions workflow per source
(`.github/workflows/ingest-*.yml`): cron-scheduled (06:00–06:50 UTC, before
the 09:15 transform), manually triggerable via `workflow_dispatch`, one
`concurrency` group per source+client so runs never overlap.

## How a run works

1. **Auth to GCP:** Workload Identity Federation — the workflow's GitHub OIDC
   token is exchanged for the source's own `ingest-<source>` credentials
   (`google-github-actions/auth`), which read that source's secrets and
   write its `raw_<source>` dataset only. No key files anywhere.
2. **Source credentials:** read at runtime from **Secret Manager in the
   client's project** (`flywheel-*` secrets). GitHub holds no client secrets
   — only non-sensitive repo *variables* (`WIF_PROVIDER` and one
   `WIF_SA_*` per job). Setup: `scripts/05-ingestion-infra.sh`, then
   [docs/phase-2-credentials.md](../docs/phase-2-credentials.md).
3. **Load pattern:** append-only landing tables, one per source entity, full
   record as a JSON `payload` column plus `_source_id`, `_modified_at`,
   `_loaded_at`, `_run_id`. Partitioned on `_loaded_at`, clustered on
   `_source_id`. Dedup/latest-record logic belongs in `staging` (Phase 3).
4. **Incremental:** per-entity watermarks in `raw_<source>._flywheel_state`
   (append-only; latest row wins). Zoho uses `If-Modified-Since`; QBO filters
   on `MetaData.LastUpdatedTime`; D-Tools full-pulls every run (small data).
   `--full-refresh` ignores watermarks.
5. **Reports, not increments:** `qbo/reports.py` lands QuickBooks' own P&L,
   Balance Sheet and Cash Flow (monthly columns, three years back) and its
   budgets. A closed month can still change, so each run pulls the whole
   window and staging reads the newest run. It shares ingest-qbo's rotating
   token and its concurrency group.
6. **Run log:** every landing writes one row to `raw_<source>._flywheel_runs`
   (entity = landing table, run_id, rows_loaded, ran_at), empty pulls
   included. An incremental table only grows when a record changes, so
   `sql/checks/fresh.sql` reads this log to tell a quiet QBO or Zoho CRM
   entity from an ingest that did not run.

## Sharp edges handled

- **QBO rotates refresh tokens.** Each refresh can return a new token and
  kill the old one. `qbo/ingest.py` writes the new token back to Secret
  Manager immediately (`ingest-qbo` has `secretVersionAdder` on that
  secret, as `ingest-dtools` does on D-Tools v2's, which Entra rotates the
  same way). This is why
  credentials live in Secret Manager, not GitHub.
- **QBO deletions never appear in a query.** A record deleted in QuickBooks
  just stops coming back, so the warehouse used to keep its last version
  (a deleted bill stayed open). Each nightly run now asks the change data
  capture endpoint for deletions (it looks back at most 30 days) and lands a
  tombstone (`status: Deleted`) in the entity's raw table; every `stg_qbo__`
  model drops a record whose newest version is a tombstone, and
  `stg_qbo__deleted` lists them. For anything older, run ingest-qbo by hand
  with `reconcile_deletes: report` (lists what QuickBooks no longer has,
  writes nothing), then `apply`.
- **Zoho data centers.** The token endpoint depends on the tenant's region
  (`ZOHO_ACCOUNTS_HOST`, default `accounts.zoho.com`); record calls follow
  the `api_domain` the token response returns.
- **Monitoring vendors have no account-list API.** Security Central exports
  from a portal or emails a scheduled report, so `vendordrop/` reads files
  someone dropped in a Cloud Storage bucket rather than calling anything.
  Formats are declared in `lib/tabular.py`, not sniffed: these reports end
  with a summary row shaped exactly like a record, and guessing wrong loads a
  fake customer instead of failing. See
  [docs/vendor-reports.md](../docs/vendor-reports.md).
- **iSolved timecards change after the fact.** A missed punch or an
  approval edits a day already pulled, and the API has no modified-time
  filter, so `isolved/ingest.py` re-pulls the last five weeks every night,
  one day per request, and staging reads each day from the newest run that
  pulled it. Setup and the first-run check:
  [docs/phase-2-credentials.md](../docs/phase-2-credentials.md) section 2c.
- **D-Tools endpoints are VERIFY-on-first-run.** Paths/pagination in
  `lib/sources.py` are best-effort; the fetcher is generic, so a wrong path
  is a one-line fix in `sources.py`.

## Layout

```
lib/util.py       pure helpers (env parsing, row building, watermarks) — stdlib only
lib/config.py     loads clients/<slug>/client.env; per-client source enablement
lib/sources.py    per-source settings: entities, fields, pagination
lib/bq.py         landing tables, loads, watermark state   (imports google-cloud-bigquery)
lib/secret_store.py  Secret Manager read/write             (imports google-cloud-secret-manager)
lib/web.py        requests session with retry/backoff
lib/runner.py     shared run scaffolding (args, logging, land+watermark)
lib/tabular.py    vendor report (.xlsx/.csv) parsing, by declared format — stdlib only
zoho/ zohobilling/ dtools/ alarmdotcom/ isolved/ qbo/   one ingest.py per API source
vendordrop/       files uploaded to the drop bucket -> raw_vendor
tests/            stdlib-only unit tests (run in CI without pip installs)
```

## Running locally

```sh
pip install --require-hashes -r pipelines/requirements.txt
gcloud auth application-default login   # or impersonate ingest-<source>
python -m pipelines.zoho.ingest --client livewire --dry-run   # plan only
python -m pipelines.zoho.ingest --client livewire --limit 25  # smoke run
```

A client without a given source simply omits `raw_<source>` from
`DATASETS_RAW` — the pipeline exits 0 with "source disabled".

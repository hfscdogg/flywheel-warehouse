"""BigQuery landing-table and watermark helpers (imports google-cloud-bigquery)."""

import json

from google.api_core.exceptions import NotFound
from google.cloud import bigquery

# Landing tables: full source record as JSON payload plus extraction metadata.
# Dedup/latest-record logic belongs in staging (Phase 3), not here.
LANDING_SCHEMA = [
    bigquery.SchemaField("payload", "JSON"),
    bigquery.SchemaField("_source_id", "STRING"),
    bigquery.SchemaField("_modified_at", "TIMESTAMP"),
    bigquery.SchemaField("_loaded_at", "TIMESTAMP"),
    bigquery.SchemaField("_run_id", "STRING"),
]

# _flywheel_* prefix is reserved for infrastructure tables (docs/conventions.md).
STATE_TABLE = "_flywheel_state"
STATE_SCHEMA = [
    bigquery.SchemaField("entity", "STRING"),
    bigquery.SchemaField("watermark", "TIMESTAMP"),
    bigquery.SchemaField("run_id", "STRING"),
    bigquery.SchemaField("recorded_at", "TIMESTAMP"),
]

# One row per entity per run, written whether or not the pull found anything.
# An incremental source's landing table only grows when a record changes, so
# its newest _loaded_at says when something last CHANGED, not when the ingest
# last RAN; a quiet entity (no purchase order edited for three days) reads as
# stale while the ingest runs green every night. sql/checks/fresh.sql reads
# this table for that. entity is the landing table's name, so the check can
# join it to the raw table a staging model reads.
RUNS_TABLE = "_flywheel_runs"
RUNS_SCHEMA = [
    bigquery.SchemaField("entity", "STRING"),
    bigquery.SchemaField("run_id", "STRING"),
    bigquery.SchemaField("rows_loaded", "INTEGER"),
    bigquery.SchemaField("ran_at", "TIMESTAMP"),
]


def client_for(cfg):
    return bigquery.Client(project=cfg.project_id, location=cfg.bq_location)


def ensure_table(bq, cfg, dataset, name, schema):
    table_id = f"{cfg.project_id}.{dataset}.{name}"
    table = bigquery.Table(table_id, schema=schema)
    if schema is LANDING_SCHEMA:
        table.time_partitioning = bigquery.TimePartitioning(field="_loaded_at")
        table.clustering_fields = ["_source_id"]
    bq.create_table(table, exists_ok=True)
    return table_id


def load_rows(bq, table_id, rows, schema):
    """Batch-load rows (atomic per call, free tier, safe to re-run: append-only)."""
    job = bq.load_table_from_json(
        rows,
        table_id,
        job_config=bigquery.LoadJobConfig(
            schema=schema,
            write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
        ),
    )
    job.result()
    return job.output_rows


def get_watermark(bq, cfg, dataset, entity):
    """Latest recorded watermark for an entity, or None (state is append-only)."""
    table_id = f"{cfg.project_id}.{dataset}.{STATE_TABLE}"
    sql = f"""
        SELECT watermark FROM `{table_id}`
        WHERE entity = @entity
        ORDER BY recorded_at DESC LIMIT 1
    """
    job = bq.query(sql, job_config=bigquery.QueryJobConfig(
        query_parameters=[bigquery.ScalarQueryParameter("entity", "STRING", entity)],
    ))
    try:
        for row in job.result():
            return row.watermark
    except Exception:
        return None  # state table absent on first run
    return None


def latest_payloads(bq, cfg, dataset, name):
    """{_source_id: newest payload} for a landing table; {} if it is absent.

    For an ingest whose next pull depends on what it landed before, not just
    on a watermark (D-Tools billing: which projects still have an invoice
    unpaid). Newest by load, since such a record can change while its
    source-side modified time stands still.
    """
    table_id = f"{cfg.project_id}.{dataset}.{name}"
    sql = f"""
        SELECT _source_id, payload FROM `{table_id}`
        WHERE _source_id IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (
          PARTITION BY _source_id ORDER BY _loaded_at DESC) = 1
    """
    try:
        rows = list(bq.query(sql).result())
    except NotFound:
        return {}  # landing table absent on first run
    out = {}
    for row in rows:
        payload = row.payload
        if isinstance(payload, str):
            payload = json.loads(payload)
        out[row._source_id] = payload
    return out


def qbo_live_records(bq, cfg, dataset, name):
    """{_source_id: summary} for every QuickBooks record whose newest landed
    version is not a deletion tombstone; {} if the table is absent.

    Ordered exactly as the staging models order (newest source-side change,
    then newest load), so "live here" means what staging would show. The
    summary is only what a person needs to recognise the record in a report:
    doc number, date, who, total and open balance.
    """
    table_id = f"{cfg.project_id}.{dataset}.{name}"
    sql = f"""
        SELECT
          _source_id,
          JSON_VALUE(payload, '$.DocNumber') AS doc_number,
          JSON_VALUE(payload, '$.TxnDate') AS txn_date,
          COALESCE(JSON_VALUE(payload, '$.VendorRef.name'),
                   JSON_VALUE(payload, '$.CustomerRef.name'),
                   JSON_VALUE(payload, '$.EntityRef.name')) AS party,
          JSON_VALUE(payload, '$.TotalAmt') AS total,
          JSON_VALUE(payload, '$.Balance') AS balance
        FROM `{table_id}`
        WHERE _source_id IS NOT NULL
        QUALIFY ROW_NUMBER() OVER (
          PARTITION BY _source_id
          ORDER BY _modified_at DESC NULLS LAST, _loaded_at DESC) = 1
          AND IFNULL(JSON_VALUE(payload, '$.status'), '') != 'Deleted'
    """
    try:
        rows = list(bq.query(sql).result())
    except NotFound:
        return {}  # landing table absent (entity never ingested)
    return {row._source_id: {
        "doc_number": row.doc_number, "txn_date": row.txn_date,
        "party": row.party, "total": row.total, "balance": row.balance,
    } for row in rows}


def set_watermark(bq, cfg, dataset, entity, watermark_iso, run_id, recorded_at):
    table_id = ensure_table(bq, cfg, dataset, STATE_TABLE, STATE_SCHEMA)
    load_rows(bq, table_id, [{
        "entity": entity,
        "watermark": watermark_iso,
        "run_id": run_id,
        "recorded_at": recorded_at,
    }], STATE_SCHEMA)


def record_run(bq, cfg, dataset, entity, run_id, rows_loaded, ran_at):
    table_id = ensure_table(bq, cfg, dataset, RUNS_TABLE, RUNS_SCHEMA)
    load_rows(bq, table_id, [{
        "entity": entity,
        "run_id": run_id,
        "rows_loaded": rows_loaded,
        "ran_at": ran_at,
    }], RUNS_SCHEMA)

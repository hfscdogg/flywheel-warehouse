"""QuickBooks Online → raw_qbo. Incremental on MetaData.LastUpdatedTime.

Sharp edge this pipeline exists to handle: QBO ROTATES REFRESH TOKENS — a
token refresh can return a new refresh token, and the old one dies. The new
value is written straight back to Secret Manager (ingest-qbo holds
secretVersionAdder on that one secret), so the pipeline stays stateless.

Second sharp edge: A DELETED RECORD NEVER SHOWS UP IN A QUERY. The query API
only returns what still exists, so a bill deleted in QuickBooks simply stops
appearing, and the warehouse kept its last version forever: still open, still
owed (Stacy, 2026-12-14: Neon Ghost bill 108453, $1,000, gone from QBO and
open here; open bills $226,289 here against $214,924 A/P in QBO). A voided
bill is an UPDATE (balance to 0), which is why voids always came through.

Two paths close it, both landing the same thing: a TOMBSTONE row in the
entity's own raw_qbo table, {"Id", "status": "Deleted", ...}, whose
_modified_at is the deletion time. Being the newest version of the record, it
is what every stg_qbo__* model's "latest" picks, and those models drop it.
The record's history stays in raw_qbo; nothing is ever deleted there.

  1. Every run: the change data capture (CDC) endpoint, which does report
     deletions, for the 30 days it can look back.
  2. On request (--reconcile-deletes): every record the warehouse holds as
     live is looked up in QuickBooks by id, and the ones QuickBooks no longer
     has are tombstoned. This is the backfill for deletions older than CDC's
     30 days, and the repair if the ingest is ever down longer than that.
"""

import logging
import os
from datetime import datetime, timedelta, timezone

from ..lib import runner, util
from ..lib.sources import QBO

log = logging.getLogger("flywheel.ingest.qbo")

REFRESH_SECRET = "flywheel-qbo-refresh-token"


def get_access_token(http, project_id):
    from ..lib import secret_store

    refresh_token = secret_store.get(project_id, REFRESH_SECRET)
    resp = http.post(
        QBO["token_url"],
        auth=(
            secret_store.get(project_id, "flywheel-qbo-client-id"),
            secret_store.get(project_id, "flywheel-qbo-client-secret"),
        ),
        data={"grant_type": "refresh_token", "refresh_token": refresh_token},
        headers={"Accept": "application/json"},
        timeout=30,
    )
    util.raise_for_status(resp, "QBO token refresh")
    body = resp.json()

    # Rotation writeback — this must happen before anything else can fail.
    new_refresh = body.get("refresh_token")
    if new_refresh and new_refresh != refresh_token:
        from ..lib import secret_store as _ss

        _ss.add_version(project_id, REFRESH_SECRET, new_refresh)
        log.info("QBO rotated the refresh token — new version written to Secret Manager")

    return body["access_token"]


# Intuit ends any Accounting API request that runs past its limit (45 seconds
# from 2026-12-15, down from 120) with a 503 or 504. The same page asked again
# takes just as long, so the session's retries cannot get past it. A smaller
# page can. These are the two statuses that mean "took too long".
TIMEOUT_STATUSES = (503, 504)
# Below this a page is not slow because of its size; fail and say so.
MIN_PAGE_SIZE = 25


def timed_out(exc):
    """True when a query failed on a 503/504, either straight from
    raise_for_status or after the session ran out of retries on one."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in TIMEOUT_STATUSES:
        return True
    text = str(exc)
    return any(f"too many {s} error responses" in text for s in TIMEOUT_STATUSES)


def fetch_page(http, token, realm_id, entity, where, start, size):
    query = (f"SELECT * FROM {entity}{where} "
             f"ORDERBY MetaData.LastUpdatedTime "
             f"STARTPOSITION {start} MAXRESULTS {size}")
    resp = http.get(
        f"{QBO['base_url']}/v3/company/{realm_id}/query",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        params={"query": query, "minorversion": QBO["minorversion"]},
        timeout=60,
    )
    util.raise_for_status(resp, f"QBO query {entity}")
    return resp.json().get("QueryResponse", {}).get(entity, [])


def fetch_entity(http, token, realm_id, entity, since, limit):
    """Page through the query API for one entity.

    A page that times out is asked for again at half the size, and the
    smaller size is kept for the rest of this entity: a company whose
    records are slow at 1000 a page stays slow.
    """
    where = ""
    if since is not None:
        where = f" WHERE MetaData.LastUpdatedTime > '{since.isoformat()}'"
    records, start, size = [], 1, QBO["page_size"]
    while True:
        try:
            page = fetch_page(http, token, realm_id, entity, where, start, size)
        except Exception as exc:
            if not timed_out(exc) or size <= MIN_PAGE_SIZE:
                raise
            smaller = max(MIN_PAGE_SIZE, size // 2)
            log.warning("QBO query %s timed out at %d rows a page from position %d; "
                        "retrying at %d", entity, size, start, smaller)
            size = smaller
            continue
        records.extend(page)
        if limit and len(records) >= limit:
            return records[:limit]
        if len(page) < size:
            break
        start += len(page)
    return records


# ── Deletions ────────────────────────────────────────────────────────────

# The CDC watermark's row in raw_qbo._flywheel_state. Not an entity name, so
# it cannot collide with a query watermark.
CDC_STATE = "_cdc_deletes"
# Intuit: changedSince may be at most 30 days back. Stay an hour inside it.
CDC_MAX_LOOKBACK = timedelta(days=30) - timedelta(hours=1)
# Each run asks again from an hour before the last one started, so a deletion
# committed while the last run was asking is not missed. A deletion seen twice
# lands twice; staging keeps one.
CDC_OVERLAP = timedelta(hours=1)
# Intuit returns at most 1000 changed records per entity per CDC call. A
# nightly window never comes close; the first (30-day) one might for a busy
# entity, and if it does the deletions past the cut are not reported.
CDC_CAP = 1000

# What --reconcile-deletes checks. Transactions only: a list record (customer,
# vendor, item, account) cannot be deleted in QuickBooks, only made inactive,
# and the query API hides inactive ones by default, so looking them up by id
# would tombstone every inactive vendor. CDC still reports a list record that
# is truly removed (a merged customer).
RECONCILE_ENTITIES = ["Bill", "VendorCredit", "Invoice", "Payment",
                      "Estimate", "PurchaseOrder", "Purchase"]
# Ids per lookup query. Small enough that a page of full records stays well
# inside Intuit's time limit; halved on a timeout like any other page.
RECONCILE_BATCH = 100
# A reconcile that would tombstone more than this share of an entity's live
# records is far more likely a broken lookup than real deletions. It stops
# rather than write, and says so.
RECONCILE_MAX_SHARE = 0.10
RECONCILE_MIN_REFUSE = 25


def tombstone(entity, record_id, deleted_at, how):
    """The row that says "this record is gone", in the shape CDC returns one:
    Id, status Deleted and MetaData.LastUpdatedTime (when it went). `how` says
    which path found it, for anyone reading raw_qbo later."""
    return {
        "Id": str(record_id),
        "domain": "QBO",
        "status": "Deleted",
        "MetaData": {"LastUpdatedTime": deleted_at},
        "_flywheel_entity": entity,
        "_flywheel_deleted_by": how,
    }


def cdc_since(watermark, now):
    """Where this run's CDC window starts, and whether there is a gap.

    From an hour before the last run's start, but never further back than
    Intuit allows. If the last run is older than that (or there is none), the
    deletions in between cannot be had from CDC: the gap flag says to run
    --reconcile-deletes.
    """
    floor = now - CDC_MAX_LOOKBACK
    if watermark is None:
        return floor, True
    start = watermark - CDC_OVERLAP
    if start < floor:
        return floor, True
    return start, False


def parse_cdc(body, entities):
    """{entity: [deleted records]} and {entity: records returned} from a CDC
    response. Changed (not deleted) records are skipped: the query pull has
    them, in full, already.

    Shape (Intuit): {"CDCResponse": [{"QueryResponse": [{"Bill": [...],
    ...}, ...]}], "time": ...}; a deleted record is {"Id", "status":
    "Deleted", "domain", "MetaData": {"LastUpdatedTime"}} and nothing else.
    """
    deleted = {e: [] for e in entities}
    returned = {e: 0 for e in entities}
    for block in body.get("CDCResponse") or []:
        for qr in block.get("QueryResponse") or []:
            for entity in entities:
                for rec in qr.get(entity) or []:
                    returned[entity] += 1
                    if rec.get("status") == "Deleted" and rec.get("Id") is not None:
                        deleted[entity].append(rec)
    return deleted, returned


def fetch_cdc(http, token, realm_id, entities, since):
    resp = http.get(
        f"{QBO['base_url']}/v3/company/{realm_id}/cdc",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        params={"entities": ",".join(entities),
                "changedSince": since.isoformat(),
                "minorversion": QBO["minorversion"]},
        timeout=60,
    )
    util.raise_for_status(resp, "QBO change data capture")
    return parse_cdc(resp.json(), entities)


def land_tombstones(bq_mod, bq, cfg, dataset, entity, records, run_id):
    """Append tombstones to the entity's landing table. Does NOT move the
    entity's query watermark: a deletion time says nothing about which
    changed records the query has already pulled."""
    if not records:
        return 0
    table_id = bq_mod.ensure_table(bq, cfg, dataset, entity.lower(), bq_mod.LANDING_SCHEMA)
    loaded_at = util.utcnow_iso()
    rows = [util.build_row(r, QBO["id_field"], QBO["modified_field"], run_id, loaded_at)
            for r in records]
    return bq_mod.load_rows(bq, table_id, rows, bq_mod.LANDING_SCHEMA)


def capture_deletes(bq_mod, bq, cfg, dataset, http, token, realm_id, run_id, now=None):
    """Land every deletion CDC reports since the last run. Returns rows landed."""
    now = now or datetime.now(timezone.utc)
    since, gap = cdc_since(bq_mod.get_watermark(bq, cfg, dataset, CDC_STATE), now)
    if gap:
        log.warning("QBO deletions: CDC can only look back to %s; any record deleted "
                    "before that and not yet tombstoned needs --reconcile-deletes",
                    since.isoformat())
    deleted, returned = fetch_cdc(http, token, realm_id, QBO["entities"], since)
    capped = [e for e, n in returned.items() if n >= CDC_CAP]
    total = 0
    for entity in QBO["entities"]:
        stones = [tombstone(entity, r["Id"],
                            util.get_path(r, QBO["modified_field"]) or now.isoformat(), "cdc")
                  for r in deleted[entity]]
        n = land_tombstones(bq_mod, bq, cfg, dataset, entity, stones, run_id)
        if n:
            log.info("%s: %d deleted in QuickBooks since %s, tombstoned",
                     entity, n, since.isoformat())
        total += n
    if capped:
        # The window is not advanced, so the next run asks for it again; a
        # reconcile is what actually gets past a cap.
        log.warning("QBO deletions: CDC returned its %d-record cap for %s; deletions "
                    "past the cut may be missing. Run with --reconcile-deletes report.",
                    CDC_CAP, ", ".join(capped))
    else:
        bq_mod.set_watermark(bq, cfg, dataset, CDC_STATE, now.isoformat(), run_id,
                             util.utcnow_iso())
    return total


def lookup_ids(http, token, realm_id, entity, ids):
    """The subset of `ids` QuickBooks still has. Asks by id in batches; a
    batch that times out is asked again in halves."""
    bad = [x for x in ids if not str(x).isdigit()]
    if bad:  # QuickBooks ids are digits; anything else must not reach a query
        raise ValueError(f"{entity}: non-numeric ids in the warehouse: {bad[:5]}")
    found, i, size = set(), 0, RECONCILE_BATCH
    while i < len(ids):
        batch = ids[i:i + size]
        quoted = ", ".join(f"'{x}'" for x in batch)
        query = (f"SELECT * FROM {entity} WHERE Id IN ({quoted}) "
                 f"MAXRESULTS {len(batch)}")
        try:
            resp = http.get(
                f"{QBO['base_url']}/v3/company/{realm_id}/query",
                headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
                params={"query": query, "minorversion": QBO["minorversion"]},
                timeout=60,
            )
            util.raise_for_status(resp, f"QBO lookup {entity}")
        except Exception as exc:
            if not timed_out(exc) or size <= 1:
                raise
            size = max(1, size // 2)
            continue
        rows = resp.json().get("QueryResponse", {}).get(entity, [])
        found.update(str(r.get("Id")) for r in rows)
        i += len(batch)
    return found


def reconcile_entity(http, token, realm_id, entity, live_here):
    """Ids the warehouse holds as live that QuickBooks no longer has.

    Raises instead of answering when the answer looks like a broken lookup:
    a share of the entity's records too large to be real deletions."""
    ids = sorted(live_here)
    if not ids:
        return []
    found = lookup_ids(http, token, realm_id, entity, ids)
    gone = [i for i in ids if i not in found]
    limit = max(RECONCILE_MIN_REFUSE, int(len(ids) * RECONCILE_MAX_SHARE))
    if len(gone) > limit:
        raise RuntimeError(
            f"{entity}: {len(gone)} of {len(ids)} records not found in QuickBooks, "
            f"more than the {limit} a reconcile will tombstone at once. That looks "
            f"like a failed lookup, not deletions; nothing was written.")
    return gone


def report_lines(entity, gone, live_here):
    """Markdown table rows for the run summary: what was (or would be)
    flagged, in terms a person can find in QuickBooks."""
    out = []
    for i in gone:
        r = live_here.get(i, {})
        out.append(f"| {entity} | {i} | {r.get('doc_number') or ''} | "
                   f"{r.get('party') or ''} | {r.get('txn_date') or ''} | "
                   f"{r.get('total') or ''} | {r.get('balance') or ''} |")
    return out


def reconcile_deletes(bq_mod, bq, cfg, dataset, http, token, realm_id, run_id,
                      apply, entities=None):
    """Find (and, with apply, tombstone) every deletion the warehouse missed.

    Report mode writes nothing to BigQuery. Either mode writes its findings to
    the GitHub run summary when there is one, so the list can be read before
    anything is applied.
    """
    entities = entities or RECONCILE_ENTITIES
    now = util.utcnow_iso()
    lines = ["| Entity | QBO id | Doc number | Vendor or customer | Date | Total | Open balance |",
             "|---|---|---|---|---|---|---|"]
    total = 0
    for entity in entities:
        live_here = bq_mod.qbo_live_records(bq, cfg, dataset, entity.lower())
        gone = reconcile_entity(http, token, realm_id, entity, live_here)
        open_gone = sum(float(live_here[i].get("balance") or 0) for i in gone)
        log.info("%s: %d of %d warehouse records no longer in QuickBooks "
                 "(open balance among them %.2f)%s", entity, len(gone),
                 len(live_here), open_gone, "" if apply else " [report only]")
        lines.extend(report_lines(entity, gone, live_here))
        if apply and gone:
            stones = [tombstone(entity, i, now, "reconcile") for i in gone]
            land_tombstones(bq_mod, bq, cfg, dataset, entity, stones, run_id)
        total += len(gone)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        head = ("Tombstoned" if apply else "Would tombstone (report only, nothing written)")
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(f"## QuickBooks deletions: {head}: {total}\n\n")
            fh.write("\n".join(lines) + "\n")
    return total


def add_args(p):
    p.add_argument(
        "--reconcile-deletes", choices=["report", "apply"],
        help="instead of the nightly pull, look up every record the warehouse holds "
             "as live and list (report) or tombstone (apply) the ones QuickBooks "
             "no longer has")
    p.add_argument(
        "--entities", default="",
        help="comma-separated entities for --reconcile-deletes "
             f"(default: {','.join(RECONCILE_ENTITIES)})")


def main():
    args, cfg, dataset, run_id = runner.setup("qbo", QBO["entities"], add_args)
    # GCP/network deps load only on real runs — --dry-run stays stdlib-only.
    from ..lib import bq as bq_mod
    from ..lib import secret_store, web

    http = web.session()
    token = get_access_token(http, cfg.project_id)
    realm_id = secret_store.get(cfg.project_id, "flywheel-qbo-realm-id")
    bq = bq_mod.client_for(cfg)

    if args.reconcile_deletes:
        entities = [e.strip() for e in args.entities.split(",") if e.strip()] or None
        bad = sorted(set(entities or []) - set(RECONCILE_ENTITIES))
        if bad:
            raise SystemExit(f"--entities: not reconcilable: {', '.join(bad)}")
        n = reconcile_deletes(bq_mod, bq, cfg, dataset, http, token, realm_id, run_id,
                              apply=args.reconcile_deletes == "apply", entities=entities)
        log.info("reconcile done: %d deleted records %s", n,
                 "tombstoned" if args.reconcile_deletes == "apply" else "found (report only)")
        return

    total = 0
    for entity in QBO["entities"]:
        since = None if args.full_refresh else bq_mod.get_watermark(bq, cfg, dataset, entity)
        records = fetch_entity(http, token, realm_id, entity, since, args.limit)
        total += runner.land(bq_mod, bq, cfg, dataset, entity, records,
                             QBO["id_field"], QBO["modified_field"], run_id)
    # After the pull, so a record changed and then deleted lands its tombstone
    # last. Skipped on a --limit smoke run, which is not a full night.
    if not args.limit:
        total += capture_deletes(bq_mod, bq, cfg, dataset, http, token, realm_id, run_id)
    log.info("done: %d rows total", total)


if __name__ == "__main__":
    main()

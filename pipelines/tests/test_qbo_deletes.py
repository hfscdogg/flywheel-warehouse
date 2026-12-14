"""Deleted QuickBooks records leave the warehouse too — stdlib only.

The query API never returns a deleted record, so until 2026-12-14 a bill
deleted in QuickBooks stayed in raw_qbo in its last state and kept counting
as owed (Stacy: Neon Ghost bill 108453, $1,000). These pin the two paths that
now land a tombstone for it, and the staging rule that drops it.
"""

import json
import os
import pathlib
import re
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from pipelines.lib import util
from pipelines.qbo import ingest

NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)
STAGING = pathlib.Path(__file__).resolve().parents[2] / "sql" / "staging"


class Resp:
    def __init__(self, body, status=200):
        self.body, self.status_code, self.text = body, status, ""
        self.url = "https://quickbooks.api.intuit.com/v3/company/1/x"

    def json(self):
        return self.body

    def raise_for_status(self):
        if self.status_code >= 400:
            err = Exception(f"{self.status_code} Server Error")
            err.response = self
            raise err


class FakeBq:
    """Stands in for pipelines.lib.bq: records what would be written."""
    LANDING_SCHEMA = []

    def __init__(self, watermark=None, live=None):
        self.watermark, self.live = watermark, live or {}
        self.loaded, self.watermarks = [], []

    def get_watermark(self, bq, cfg, dataset, entity):
        assert entity == ingest.CDC_STATE
        return self.watermark

    def set_watermark(self, bq, cfg, dataset, entity, wm, run_id, at):
        self.watermarks.append((entity, wm))

    def ensure_table(self, bq, cfg, dataset, name, schema):
        return f"p.{dataset}.{name}"

    def load_rows(self, bq, table_id, rows, schema):
        self.loaded.append((table_id, rows))
        return len(rows)

    def qbo_live_records(self, bq, cfg, dataset, name):
        return self.live.get(name, {})


def cdc_body(per_entity):
    return {"CDCResponse": [{"QueryResponse": [
        {e: recs} for e, recs in per_entity.items()]}], "time": "x"}


def deleted(i, when="2026-12-13T09:00:00-08:00"):
    return {"domain": "QBO", "status": "Deleted", "Id": str(i),
            "MetaData": {"LastUpdatedTime": when}}


class TestCdcWindow(unittest.TestCase):
    def test_overlaps_the_last_run(self):
        since, gap = ingest.cdc_since(NOW - timedelta(days=1), NOW)
        self.assertEqual(since, NOW - timedelta(days=1, hours=1))
        self.assertFalse(gap)

    def test_never_past_intuits_30_days(self):
        since, gap = ingest.cdc_since(NOW - timedelta(days=60), NOW)
        self.assertEqual(since, NOW - ingest.CDC_MAX_LOOKBACK)
        self.assertLess(NOW - since, timedelta(days=30))
        self.assertTrue(gap)

    def test_first_run_is_a_gap(self):
        since, gap = ingest.cdc_since(None, NOW)
        self.assertTrue(gap)
        self.assertEqual(since, NOW - ingest.CDC_MAX_LOOKBACK)


class TestParseCdc(unittest.TestCase):
    def test_keeps_only_deletions(self):
        body = cdc_body({"Bill": [deleted(108453), {"Id": "5", "Balance": 10,
                                                    "MetaData": {}}],
                         "Invoice": [deleted(7)]})
        gone, returned = ingest.parse_cdc(body, ["Bill", "Invoice", "Payment"])
        self.assertEqual([r["Id"] for r in gone["Bill"]], ["108453"])
        self.assertEqual([r["Id"] for r in gone["Invoice"]], ["7"])
        self.assertEqual(gone["Payment"], [])
        self.assertEqual(returned, {"Bill": 2, "Invoice": 1, "Payment": 0})

    def test_empty_response(self):
        gone, _ = ingest.parse_cdc({}, ["Bill"])
        self.assertEqual(gone, {"Bill": []})


class Http:
    def __init__(self, body):
        self.body, self.calls = body, []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append((url, params))
        return Resp(self.body)


class TestCaptureDeletes(unittest.TestCase):
    def run_capture(self, body, watermark=NOW - timedelta(days=1)):
        bq, http = FakeBq(watermark=watermark), Http(body)
        n = ingest.capture_deletes(bq, None, None, "raw_qbo", http, "tok", "1",
                                   "qbo-run", now=NOW)
        return n, bq, http

    def test_tombstone_lands_in_the_entitys_own_table(self):
        n, bq, http = self.run_capture(cdc_body({"Bill": [deleted(108453)]}))
        self.assertEqual(n, 1)
        (table, rows), = bq.loaded
        self.assertEqual(table, "p.raw_qbo.bill")
        row = rows[0]
        self.assertEqual(row["_source_id"], "108453")
        self.assertEqual(row["payload"]["status"], "Deleted")
        self.assertEqual(row["payload"]["_flywheel_deleted_by"], "cdc")
        # The deletion time, so it sorts after every real version.
        self.assertEqual(row["_modified_at"],
                         util.normalize_ts("2026-12-13T09:00:00-08:00"))

    def test_asks_for_every_entity_since_the_window_start(self):
        _, _, http = self.run_capture(cdc_body({}))
        url, params = http.calls[0]
        self.assertTrue(url.endswith("/v3/company/1/cdc"))
        self.assertEqual(params["entities"].split(","), ingest.QBO["entities"])
        self.assertIn("VendorCredit", params["entities"])
        self.assertEqual(params["changedSince"],
                         (NOW - timedelta(days=1, hours=1)).isoformat())

    def test_advances_its_own_watermark_not_the_entitys(self):
        _, bq, _ = self.run_capture(cdc_body({"Bill": [deleted(1)]}))
        self.assertEqual(bq.watermarks, [(ingest.CDC_STATE, NOW.isoformat())])

    def test_a_capped_entity_holds_the_window(self):
        many = [{"Id": str(i), "MetaData": {}} for i in range(ingest.CDC_CAP)]
        _, bq, _ = self.run_capture(cdc_body({"Invoice": many}))
        self.assertEqual(bq.watermarks, [])

    def test_nothing_deleted_writes_nothing_but_the_watermark(self):
        n, bq, _ = self.run_capture(cdc_body({"Bill": [{"Id": "1", "MetaData": {}}]}))
        self.assertEqual((n, bq.loaded), (0, []))
        self.assertEqual(len(bq.watermarks), 1)


class LookupHttp:
    """QuickBooks that still has `present` ids; times out batches > max_ok."""

    def __init__(self, present, max_ok=10**9, entity="Bill"):
        self.present, self.max_ok, self.entity = set(present), max_ok, entity
        self.batches = []

    def get(self, url, headers=None, params=None, timeout=None):
        ids = re.findall(r"'(\d+)'", params["query"])
        self.batches.append(len(ids))
        if len(ids) > self.max_ok:
            return Resp({}, status=504)
        return Resp({"QueryResponse": {self.entity: [
            {"Id": i} for i in ids if i in self.present]}})


def live(ids, balance="100"):
    return {str(i): {"doc_number": f"D{i}", "txn_date": "2026-06-01",
                     "party": "Neon Ghost", "total": balance, "balance": balance}
            for i in ids}


class TestReconcile(unittest.TestCase):
    def test_finds_what_quickbooks_no_longer_has(self):
        http = LookupHttp(present=[str(i) for i in range(1, 300) if i != 42])
        gone = ingest.reconcile_entity(http, "tok", "1", "Bill", live(range(1, 300)))
        self.assertEqual(gone, ["42"])
        self.assertTrue(all(n <= ingest.RECONCILE_BATCH for n in http.batches))

    def test_a_timed_out_batch_is_asked_in_halves(self):
        http = LookupHttp(present=[str(i) for i in range(1, 101)], max_ok=30)
        gone = ingest.reconcile_entity(http, "tok", "1", "Bill", live(range(1, 101)))
        self.assertEqual(gone, [])
        self.assertEqual(http.batches[:3], [100, 50, 25])

    def test_refuses_when_too_much_is_missing(self):
        http = LookupHttp(present=[])
        with self.assertRaisesRegex(RuntimeError, "nothing was written"):
            ingest.reconcile_entity(http, "tok", "1", "Bill", live(range(1, 500)))

    def test_rejects_non_numeric_ids(self):
        with self.assertRaises(ValueError):
            ingest.lookup_ids(LookupHttp([]), "tok", "1", "Bill", ["1' OR '1'='1"])

    def run_reconcile(self, apply):
        bq = FakeBq(live={"bill": live([108453, 2, 3], balance="1000")})
        http = LookupHttp(present=["2", "3"])
        with tempfile.NamedTemporaryFile("r+", suffix=".md") as fh, \
                mock.patch.dict(os.environ, {"GITHUB_STEP_SUMMARY": fh.name}):
            n = ingest.reconcile_deletes(bq, None, None, "raw_qbo", http, "tok", "1",
                                         "qbo-run", apply=apply, entities=["Bill"])
            summary = pathlib.Path(fh.name).read_text()
        return n, bq, summary

    def test_report_writes_nothing_to_bigquery(self):
        n, bq, summary = self.run_reconcile(apply=False)
        self.assertEqual(n, 1)
        self.assertEqual(bq.loaded, [])
        self.assertIn("report only", summary)
        self.assertIn("| Bill | 108453 | D108453 | Neon Ghost | 2026-06-01 | 1000 | 1000 |",
                      summary)

    def test_apply_tombstones_only_the_missing(self):
        n, bq, _ = self.run_reconcile(apply=True)
        (table, rows), = bq.loaded
        self.assertEqual(table, "p.raw_qbo.bill")
        self.assertEqual([r["_source_id"] for r in rows], ["108453"])
        self.assertEqual(rows[0]["payload"]["_flywheel_deleted_by"], "reconcile")

    def test_list_entities_are_never_reconciled(self):
        # Inactive vendors and customers are hidden from the query API, so a
        # lookup by id would tombstone them.
        for e in ("Customer", "Vendor", "Item", "Account"):
            self.assertNotIn(e, ingest.RECONCILE_ENTITIES)


class TestStagingDropsTombstones(unittest.TestCase):
    """Every stg_qbo__ model that takes the latest version of a raw_qbo
    entity must drop it when that version is a tombstone, AFTER ranking
    (a WHERE before the window would resurrect the previous version)."""

    ENTITY_TABLES = {e.lower() for e in ingest.QBO["entities"]}

    def test_every_entity_model_filters_after_ranking(self):
        checked = 0
        for path in sorted(STAGING.glob("stg_qbo__*.sql")):
            if path.stem == "stg_qbo__deleted":
                continue
            sql = path.read_text()
            tables = set(re.findall(r"FROM raw_qbo\.(\w+)", sql)) & self.ENTITY_TABLES
            if not tables:
                continue
            checked += 1
            with self.subTest(model=path.stem):
                self.assertRegex(
                    sql,
                    r"\) = 1\n(?:\s*--[^\n]*\n)*\s*AND IFNULL\(JSON_VALUE\(payload, "
                    r"'\$\.status'\), ''\) != 'Deleted'")
        self.assertGreaterEqual(checked, 13)

    def test_deleted_model_reads_every_entity(self):
        sql = (STAGING / "stg_qbo__deleted.sql").read_text()
        self.assertEqual(set(re.findall(r"FROM raw_qbo\.(\w+)", sql)), self.ENTITY_TABLES)


if __name__ == "__main__":
    unittest.main()

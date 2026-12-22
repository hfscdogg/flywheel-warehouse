"""Vendor reports from Drive folders land exactly where uploads of them do."""

import unittest

from pipelines.drivedrop import ingest
from pipelines.lib import tabular


class Config(unittest.TestCase):
    def test_parses_format_to_folder(self):
        self.assertEqual(ingest.parse_config("parasol/invoice=F1"), {"parasol/invoice": "F1"})
        self.assertEqual(ingest.parse_config(None), {})

    def test_an_unknown_format_is_refused(self):
        with self.assertRaises(SystemExit):
            ingest.parse_config("parasol/invoices=F1")
        with self.assertRaises(SystemExit):
            ingest.parse_config("parasol/invoice")

    def test_livewire_drops_name_known_formats(self):
        from pipelines.lib import config
        drops = ingest.parse_config(config.load_client("livewire").env.get("DRIVE_DROPS"))
        self.assertIn("parasol/invoice", drops)
        for fmt_key in drops:
            self.assertIn(fmt_key, tabular.FORMATS)


class Plan(unittest.TestCase):
    def test_new_files_only_and_folders_ignored(self):
        files = [
            {"id": "a", "name": "INV-1.pdf", "md5Checksum": "1", "size": "10"},
            {"id": "b", "name": "INV-2.pdf", "md5Checksum": "2", "size": "10"},
            {"id": "c", "name": "old", "mimeType": "application/vnd.google-apps.folder"},
            {"id": "d", "name": "huge.pdf", "md5Checksum": "4", "size": str(ingest.MAX_BYTES + 1)},
        ]
        to_load, skipped = ingest.plan(files, {"a:1"})
        self.assertEqual([f["id"] for f in to_load], ["b"])
        self.assertEqual(skipped, [("huge.pdf", "over the size cap")])

    def test_lands_in_the_table_staging_reads(self):
        # The Drive route writes tabular.table_name(fmt), the very table a
        # bucket upload of the same format writes; staging must read it.
        import pathlib
        root = pathlib.Path(__file__).resolve().parents[2]
        model = (root / "sql" / "staging" / "stg_vendor__parasol_accounts.sql").read_text()
        self.assertIn(f"raw_vendor.{tabular.table_name('parasol/invoice')}", model)


class Read(unittest.TestCase):
    F = {"id": "a", "name": "IN1.pdf", "md5Checksum": "1", "modifiedTime": "2026-12-13T14:30:00Z"}

    def test_a_refused_file_is_recorded_and_does_not_stop_the_rest(self):
        # December 2026: one invoice the parser refused raised out of the
        # loop, and no Parasol file loaded for two weeks.
        records, info = ingest.read(b"not a pdf", self.F, "parasol/invoice")
        self.assertEqual((records, info["ok"], info["rows"]), ([], False, 0))
        self.assertTrue(info["problem"])

    def test_the_month_billed_goes_on_the_file_and_its_rows(self):
        from pipelines.tests import test_parasol_1plan as one
        data = one.invoice(one.ENHANCED, one.ESSENTIAL).replace(
            b"stream\n", b"stream\n" + b"".join(
                b"BT <" + r.encode().hex().encode() + b"> Tj ET\n"
                for r in ("Billing period", "1-31 December 2026")), 1)
        records, info = ingest.read(data, self.F, "parasol/invoice")
        self.assertEqual((info["ok"], info["rows"], info["period"]), (True, 3, "2026-12"))
        self.assertEqual({r["INVOICE_PERIOD"] for r in records}, {"2026-12"})


class Script(unittest.TestCase):
    def test_the_apps_script_saves_into_the_configured_folders(self):
        import pathlib
        from pipelines.lib import config
        root = pathlib.Path(__file__).resolve().parents[2]
        script = (root / "scripts" / "apps-script" / "save-vendor-documents.gs").read_text()
        env = config.load_client("livewire").env
        for folder in list(ingest.parse_config(env.get("DRIVE_DROPS")).values()) + [
                env.get("SC_STATEMENT_DRIVE_FOLDER_ID")]:
            self.assertIn(folder, script)
        # The installed trigger calls this name; renaming it would silently
        # stop the daily save.
        self.assertIn("function saveSecurityCentralStatements()", script)

    def test_the_parasol_rule_takes_the_1plan_invoice_and_nothing_else(self):
        # The October 2026 invoice came from ADI accounting, not
        # accounting@getparasol.com, as IN2129859.pdf: the rule must find
        # that thread, and its file filter must keep everything else out.
        import pathlib, re
        root = pathlib.Path(__file__).resolve().parents[2]
        script = (root / "scripts" / "apps-script" / "save-vendor-documents.gs").read_text()
        rule = script[script.index("name: 'Parasol invoice'"):]
        query = re.search(r"query: '([^']+)'", rule).group(1)
        self.assertIn("subject:invoice", query)
        self.assertIn("Parasol", query)
        pattern = re.search(r"fileName: /(.+)/i,", rule).group(1).replace("\\\\", "\\")
        name_ok = re.compile(pattern, re.I)
        for good in ("IN2129859.pdf", "Parasol_Invoice_May_2026.pdf", "invoice-123.pdf"):
            self.assertTrue(name_ok.match(good), good)
        for bad in ("image001.pdf", "W9.pdf", "flyer.pdf"):
            self.assertFalse(name_ok.match(bad), bad)
        self.assertIn("rule.fileName.test(name)", script)


if __name__ == "__main__":
    unittest.main()

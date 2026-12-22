"""The Apps Script that saves vendor statements and asks for missing ones.

A vendor must never be told a document is missing when it arrived and we lost
it, which is what happened to November and December 2026: Security Central's
statement sat in Trash, and Parasol's invoices were in Drive behind one the
loader could not read. Each test is a day in the life of the installed script,
run in Node against pretend Google services (vendor_script_harness.js).
"""
import copy
import json
import pathlib
import shutil
import subprocess
import unittest

HARNESS = pathlib.Path(__file__).with_name("vendor_script_harness.js")
SC, PARASOL = "1xZ69hFsIiyeRpyHSAHbwgF6Zyb33tYxJ", "1ySe-ZKAqJtMMcsQoVsqz9pV9N-MuzbJ2"

STATEMENT = {"vendor": "securitycentral", "kinds": ["save", "vendor"], "date": "2026-12-24",
             "subject": "[AP:1] Statement EMail", "files": ["000312-20261225.pdf", "Christmas.docx"]}
INVOICE = {"vendor": "parasol", "kinds": ["save", "vendor"], "date": "2027-01-10",
           "subject": "[AP:2] Your January 2027 1Plan|Parasol invoice (IN2200001)", "files": ["IN2200001.pdf"]}
# Everything through December in hand, so a test shows only what it is about.
SETTLED = {"today": "2027-01-04", "live": True, "mail": [], "team": [], "props": {},
           "drive": {SC: [{"name": "000312-20261225.pdf", "saved": "2026-12-26"}],
                     PARASOL: [{"name": "IN2131000.pdf", "saved": "2026-12-23"},
                               {"name": "IN2132201.pdf", "saved": "2026-12-14"}]},
           "warehouse": {"securitycentral": [{"file": "000312-20261225.pdf", "ok": True, "period": "2026-12"}],
                         "parasol": [{"file": "IN2131000.pdf", "ok": True, "period": "2026-11"},
                                     {"file": "IN2132201.pdf", "ok": True, "period": "2026-12"}]}}


def day(**changes):
    world = copy.deepcopy(SETTLED)
    world.update(copy.deepcopy(changes))
    out = subprocess.run(["node", str(HARNESS)], input=json.dumps(world), text=True,
                         capture_output=True, check=True)
    return json.loads(out.stdout)


def no_statement(**changes):
    """December's Security Central statement nowhere to be found."""
    return day(**{"drive": dict(SETTLED["drive"], **{SC: []}),
                  "warehouse": dict(SETTLED["warehouse"], securitycentral=[]), **changes})


@unittest.skipUnless(shutil.which("node"), "needs Node to run the Apps Script")
class VendorScript(unittest.TestCase):
    def test_nothing_is_sent_when_everything_arrived(self):
        got = day()
        self.assertIsNone(got["error"])
        self.assertEqual(got["sent"], [])

    def test_a_missing_statement_asks_the_vendor_with_stacy_copied(self):
        [mail] = no_statement()["sent"]
        self.assertEqual((mail["to"], mail["cc"], mail["replyTo"]),
                         ("accounting@security-central.com", "stacy@getlivewire.com", "ap@getlivewire.com"))
        self.assertEqual(mail["subject"], "Livewire's December 2026 monitoring statement has not reached us")
        self.assertTrue(mail["body"].startswith("Security Central Accounting:\n\nAI/Human Content Below:\n\nTL;DR"))
        self.assertTrue(mail["body"].endswith("Henry"))
        self.assertNotIn("\u2014", mail["body"])

    def test_not_before_it_is_a_week_late_and_not_on_a_holiday(self):
        for today in ("2026-12-28", "2026-12-31", "2027-01-01", "2027-01-02"):
            self.assertEqual(no_statement(today=today)["sent"], [], today)

    def test_no_vendor_hears_from_us_before_the_agreed_first_day(self):
        # December's Parasol invoice gone from everywhere is overdue on Dec 28.
        gone = {"drive": dict(SETTLED["drive"], **{PARASOL: SETTLED["drive"][PARASOL][:1]}),
                "warehouse": dict(SETTLED["warehouse"], parasol=SETTLED["warehouse"]["parasol"][:1])}
        self.assertEqual(day(today="2026-12-28", **gone)["sent"], [])
        self.assertEqual([m["to"] for m in day(today="2027-01-04", **gone)["sent"]], ["accounting@getparasol.com"])

    def test_until_live_only_the_owner_gets_a_sample(self):
        got = no_statement(live=False)
        [mail] = got["sent"]
        self.assertEqual(mail["to"], "owner@example.com")
        self.assertNotIn("cc", mail)
        self.assertIn("accounting@security-central.com, copy stacy@getlivewire.com", mail["body"])
        # Going live afterwards still sends the first request, not a reminder.
        self.assertNotIn("asked:securitycentral:2026-12", got["props"])

    def test_a_statement_in_trash_is_saved_and_not_asked_for(self):
        got = no_statement(mail=[dict(STATEMENT, trash=True)])
        self.assertEqual([f["name"] for f in got["saved"]], ["000312-20261225.pdf"])
        self.assertEqual(got["sent"], [])

    def test_one_email_then_reminders_ten_days_apart_and_no_more_than_three(self):
        asked = lambda n, last: {"asked:securitycentral:2026-12": json.dumps({"count": n, "last": last})}
        self.assertEqual(no_statement(today="2027-01-08", props=asked(1, "2027-01-04"))["sent"], [])
        [mail] = no_statement(today="2027-01-14", props=asked(1, "2027-01-04"))["sent"]
        self.assertTrue(mail["subject"].startswith("Reminder: "))
        got = no_statement(today="2027-02-05", props=dict(asked(3, "2027-01-25"), **{
            "asked:parasol:2027-01": json.dumps({"count": 1, "last": "2027-02-01"}),
            "asked:securitycentral:2027-01": json.dumps({"count": 1, "last": "2027-02-01"})}))
        self.assertEqual([m["to"] for m in got["sent"]], ["owner@example.com"])

    def test_a_file_the_warehouse_did_not_load_is_our_problem(self):
        # December 2026: both Parasol invoices saved, the loader failing nightly.
        got = day(today="2026-12-22", warehouse=dict(SETTLED["warehouse"], parasol=[]))
        self.assertEqual([m["to"] for m in got["sent"]], ["owner@example.com"])
        self.assertIn("IN2132201.pdf", got["sent"][0]["body"])
        again = day(today="2026-12-23", warehouse=dict(SETTLED["warehouse"], parasol=[]), props=got["props"])
        self.assertEqual(again["sent"], [])

    def test_our_declined_card_is_not_the_vendors_fault(self):
        failed = {"vendor": "parasol", "kinds": ["declined"], "date": "2027-01-10",
                  "subject": "Action required: your January 2027 1Plan|Parasol invoice payment failed"}
        got = day(today="2027-01-20", mail=[failed])
        self.assertEqual([m["to"] for m in got["sent"]], ["owner@example.com"])
        self.assertIn("card was declined", got["sent"][0]["body"])

    def test_the_accounting_teams_own_copy_counts_as_arrived(self):
        got = no_statement(team=[{"vendor": "Security Central", "name": "Security Central Statement 12/25/26.pdf",
                                  "saved": "2026-12-28"}])
        self.assertEqual([m["to"] for m in got["sent"]], ["owner@example.com"])
        got = no_statement(team=[{"vendor": "Security Central", "name": "Security Central Cancel Form.pdf",
                                  "saved": "2026-12-28"}])
        self.assertEqual([m["to"] for m in got["sent"]], ["accounting@security-central.com"])

    def test_a_vendor_pdf_the_save_rule_missed_holds_the_email(self):
        got = no_statement(mail=[dict(STATEMENT, kinds=["vendor"], files=["Statement.pdf"], date="2026-12-28")])
        self.assertEqual([m["to"] for m in got["sent"]], ["owner@example.com"])

    def test_the_monthly_parasol_invoice_is_told_from_a_one_off(self):
        got = day(today="2027-01-20", mail=[INVOICE])
        self.assertEqual((got["saved"][0]["description"], got["sent"]), ("period: 2027-01", []))
        one_off = dict(INVOICE, date="2027-01-08", subject="Your January 8, 2027 1Plan|Parasol invoice (IN2199999)",
                       files=["IN2199999.pdf"], label=True)
        got = day(today="2027-01-20", mail=[one_off],
                  drive=dict(SETTLED["drive"], **{PARASOL: SETTLED["drive"][PARASOL] + [
                      {"name": "IN2199999.pdf", "saved": "2027-01-09"}]}),
                  warehouse=dict(SETTLED["warehouse"], parasol=SETTLED["warehouse"]["parasol"] + [
                      {"file": "IN2199999.pdf", "ok": True}]))
        [mail] = got["sent"]
        self.assertEqual((mail["to"], mail["subject"]),
                         ("accounting@getparasol.com", "Livewire's January 2027 Parasol invoice has not reached us"))

    def test_november_was_asked_for_by_hand(self):
        missing = dict(SETTLED["warehouse"], parasol=SETTLED["warehouse"]["parasol"][1:])
        drive = dict(SETTLED["drive"], **{PARASOL: SETTLED["drive"][PARASOL][1:]})
        self.assertEqual(day(today="2026-12-29", warehouse=missing, drive=drive)["sent"], [])
        [mail] = day(warehouse=missing, drive=drive)["sent"]
        self.assertEqual(mail["subject"], "Reminder: Livewire's November 2026 Parasol invoice has not reached us")

    def test_no_vendor_email_when_the_warehouse_does_not_answer(self):
        got = no_statement(warehouse="down")
        self.assertEqual(got["sent"], [])
        self.assertIn("did not answer", got["error"])


if __name__ == "__main__":
    unittest.main()

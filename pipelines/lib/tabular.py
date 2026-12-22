"""Parse vendor export files (.xlsx / .csv) into records. Standard library only.

Monitoring vendors hand over reports, not APIs, and the reports are shaped for
human eyes: a header row that may be absent, `sep=,` preambles, separator rows
between records, and trailing summary lines. Each known report is described by
a format spec rather than sniffed, because guessing wrong here silently
mislabels columns instead of failing loudly.
"""

import csv
import io
import re
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime

from . import pdftext

NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"

# Known vendor report formats, keyed by "<vendor>/<report>" — which is also
# the drop-bucket prefix an employee uploads into, so the key uses the
# vendor's own name for the report rather than ours.
#   columns:   None -> the file's first row is the header
#              [...] -> the file has no header; these name the columns in order
#   id_column: which parsed column identifies the record (the landing _source_id)
#   table:     landing table under raw_vendor. Named separately from the key
#              because the drop folder is named for the vendor's report and
#              the table for what it holds: "allaccounts" is the roster
#              scripts/08-vendor-roster.sh already loads into
#              securitycentral_accounts (both paths must land in one table),
#              and "customercount" is really a weekly status feed. The table
#              name is also what sql/staging/stg_vendor__<table>.sql reads.
#   require:   column -> regex every real record must match. These reports end
#              with a counts row that has the right shape but nonsense values
#              ("0, 1, 520, 67"), so shape alone cannot separate data from
#              summary; a date column that must look like a date can.
FORMATS = {
    # SCAN portal "All Accounts" export: header row, one row per contact, with
    # "ACCOUNT: X" separator rows between records. Carries street addresses.
    # Not schedulable at the central station — uploaded when someone requests
    # a fresh one, which is why status comes from the weekly report below.
    "securitycentral/allaccounts": {
        "columns": None,
        "id_column": "ACCOUNT",
        "table": "securitycentral_accounts",
        "require": {"STARTED": r"^\d{4}-\d{2}-\d{2}"},
    },
    # Scheduled Manitou "Customer Count" report: no header, a `sep=,` preamble,
    # and a trailing summary row. Name and account are packed into one field
    # ("William Goodrum (Cottage) [A1651/1857]"). No address — this is the
    # weekly status feed, joined to the roster above on CONTRACT.
    "securitycentral/customercount": {
        "columns": ["CONTRACT", "SUBSCRIBER", "STATUS", "STARTED"],
        "id_column": "CONTRACT",
        "table": "securitycentral_status",
        "require": {"STARTED": r"^\d{1,2}/\d{1,2}/\d{4}$"},
    },
    # Parasol's monthly invoice, which is also the only roster they give us:
    # one line item per monitored account, carrying name, address, service
    # tier and — uniquely among our vendors — the rate we are charged for
    # that specific account. A leak found here comes with its own price tag
    # instead of an estimate.
    #
    # `pdf_probe` marks the format as PDF and names a string that must appear
    # in the extracted text; see pdftext.detect_shift. `id_column` is the
    # synthesised ACCOUNT key, since Parasol prints no account number.
    # Alarm.com dealer-site "Custom List" export. Preamble lines carry a
    # single cell each and are skipped as separator rows; the 43-column header
    # is then the first row wide enough to be one.
    #
    # This export carries CS Account Prefix + CS Account Number — Security
    # Central's own account number for the same property. That is an exact
    # cross-vendor key, which the address heuristic is only ever an
    # approximation of, so it is assembled here as SC_ACCOUNT.
    "alarmdotcom/customerlist": {
        "columns": None,
        "id_column": "Customer ID",
        "table": "alarmdotcom_accounts",
        # Two columns arrive wrapped for Excel's benefit: the id as a
        # =HYPERLINK() formula and the account number as ="1047".
        "clean": {
            "Customer ID": r"(\d+)\s*\)\s*$",
            "CS Account Number": r'="?([^"]*)"?$',
        },
        "derive": {"SC_ACCOUNT": ("CS Account Prefix", "CS Account Number")},
        "require": {"Customer ID": r"^\d+$"},
    },
    # Alarm.com dealer-site billing export ("Service Excel"). ONE ROW PER
    # CHARGE, not per account: every account has a "Monthly Fee" row plus a
    # row for each add-on it carries, so an account's real monthly cost is
    # the SUM of its rows. Reading one row as the account's cost understates
    # the bill by about eight times, which is the whole reason this is
    # written down here.
    #
    # Charge Type separates the recurring bill from one-offs: FutureService
    # is next month's charge, while Service and Activation are prorations
    # and setup fees already incurred. Both are landed — they are real money
    # and dropping them here would hide it — and staging is where the
    # recurring figure is taken, so the distinction stays visible.
    #
    # The file is UTF-16 and tab-separated, which csv_rows detects.
    "alarmdotcom/billing": {
        "columns": None,
        "id_column": "CHARGE_KEY",
        "table": "alarmdotcom_billing",
        # No natural key: the export numbers nothing. Account, charge and
        # date together are unique across the file (4,848 of 4,848 rows) and
        # stable month to month, which is what the landing _source_id needs.
        "derive_key": ("CHARGE_KEY",
                       ("Customer ID", "Charge Description", "Charge Date")),
        "require": {"Charge Amount": r"^-?\d+(\.\d+)?$"},
    },
    # Security Central "Customer System Recurring": what the central station
    # bills us, per account, per month. The roster and weekly feeds carry no
    # price at all, so this is the only place a Security Central account's
    # cost comes from.
    #
    # ONE ROW PER RESOURCE, not per account: an account's Monitoring line
    # plus any test lines it carries.
    #
    # The Monthly Amount column is ALREADY normalized to a month by the
    # vendor — a yearly resource prints 4.58333, being $55 a year over 12 —
    # so quarterly and yearly rows need no conversion here and must not be
    # given one. Frq is landed so that stays checkable.
    "securitycentral/recurring": {
        "columns": None,
        "id_column": "LINE_KEY",
        "table": "securitycentral_recurring",
        "pdf_probe": "Security Central",
        "require": {"MONTHLY_AMOUNT": r"^\d+(\.\d+)?$"},
    },
    "parasol/invoice": {
        "columns": None,
        "id_column": "ACCOUNT",
        "table": "parasol_accounts",
        "pdf_probe": "Parasol",
        # Only the rate is required. A missing ZIP makes an account
        # unmatchable, not unreal — dropping it here would hide a line we are
        # billed for, which is the opposite of the point.
        "require": {"RATE": r"^\d+\.\d\d$"},
    },
}

# One invoice line item spans several drawn runs. Their ORDER is not reliable:
# some items carry an "Upgrade"/"Downgrade" prefix run, long customer names
# wrap onto a second run, and a missing address line shifts everything after
# it. Positional parsing silently mislabelled 8 of 285 accounts and collided
# three more onto one key — both of which lose an account we are paying for.
# So fields are identified by what they contain, not where they sit.
_PARASOL_ITEM = re.compile(r"Parasol Monitoring Service\s*--\s*(\w+)")
_MONEY = re.compile(r"^\d+(?:\.\d\d)?$")
_ZIP = re.compile(r"\b\d{5}\b")
# Trailing glyphs from the vendor's contact icons ride along on the name run.
_NAME_ICONS = re.compile(r"[y+]{1,3}(?=\s*\||\s*$)")


# Since October 2026 Parasol bills through 1Plan, and the invoice is a
# different document: a SERVICE DETAIL section per tier, each account drawn
# as five runs (client, location, service address, the OVRC account as
# "Last, First ** | label", amount), with a stated count, rate and subtotal
# per tier. The OVRC line is the old invoice's "Last, First | label", so
# SUBSCRIBER and LABEL come from it and ACCOUNT stays the same key an account
# had on the old invoice. The parse reconciles every tier against the
# document's own count and subtotal and raises on any difference, so a layout
# it misreads lands nothing rather than an audit short of accounts.
#
# December 2026 brought two variations. An account may have no "| label" on
# its OVRC line ("Lovelace, Ada*"), so the OVRC run is whatever follows the
# address. And a plan bought on its own ("Select, 1-year monthly") is billed
# on a separate invoice, dated the day it renews: its heading reads
# "1 x 15.00 | SKU" and a coverage period ("8 Dec 2026 to 7 Jan 2027") stands
# where the OVRC account would.
_1PLAN_TIER = re.compile(r"^(\d+) (?:services\s*\|\s*(\d+\.\d\d) each|x (\d+\.\d\d))\s*\|\s*(\S+)$")
_1PLAN_COVERAGE = re.compile(r"^\d{1,2} [A-Z][a-z]{2} \d{4} to \d{1,2} [A-Z][a-z]{2} \d{4}$")
_1PLAN_SUBTOTAL = re.compile(r"^(\w[\w ,-]*) subtotal$")
_1PLAN_AMOUNT = re.compile(r"^-?\$?\d{1,3}(?:,\d{3})*\.\d\d$")
# The ZIP is missing on some lines ("11013 Lantern Way, Richmond, VA"); the
# account still lands, unmatchable by ZIP, rather than being dropped.
_1PLAN_ADDRESS = re.compile(r"^(?P<street>.+?),\s*(?P<city>[^,]+),\s*(?P<state>[A-Z]{2})"
                            r"(?:,\s*(?P<zip>\d{5})(?:-\d{4})?)?$")
_1PLAN_NOISE = re.compile(r"^(IN\d+|Page \d+ of \d+|SERVICE DETAIL|CLIENT, LOCATION & SERVICE ADDRESS|"
                          r"OVRC ACCOUNT|COVERAGE|AMOUNT|Livewire, LLC)$")
_OVRC_MARKS = re.compile(r"\*+")
_1PLAN_CLIENT_MARKS = re.compile(r"[*+]+$")
_1PLAN_CONTINUED = re.compile(r"\s+CONTINUED$")


def _money(text):
    return float(text.replace("$", "").replace(",", ""))


def _ovrc_at(pending):
    """Where an account's OVRC (or coverage) run starts in the runs drawn
    before its amount, or None if these runs are not an account."""
    piped = [n for n, p in enumerate(pending) if "|" in p]
    if piped:
        return max(piped)
    address = [n for n, p in enumerate(pending) if _1PLAN_ADDRESS.match(p)]
    return max(address) + 1 if address and max(address) + 1 < len(pending) else None


_1PLAN_PERIOD = re.compile(r"^\d{1,2}-\d{1,2} ([A-Z][a-z]+ \d{4})$")


def invoice_period(data, fmt_key):
    """'YYYY-MM' the monthly invoice bills for, or None where the document
    names no month (a one-off plan invoice, any other report). The vendor
    alerts (scripts/apps-script/) use it to tell which months have arrived."""
    if fmt_key != "parasol/invoice":
        return None
    lines = pdftext.lines(data, FORMATS[fmt_key]["pdf_probe"])
    for label, value in zip(lines, lines[1:]):
        month = _1PLAN_PERIOD.match(value) if label == "Billing period" else None
        if month:
            return datetime.strptime(month.group(1), "%B %Y").strftime("%Y-%m")
    return None


def parse_parasol_1plan(lines):
    """Accounts from a 1Plan-issued Parasol invoice (October 2026 on)."""
    start = lines.index("SERVICE DETAIL")
    records, pending = [], []
    tier = rate = None
    expected = {}
    seen = {}
    i = start
    while i < len(lines):
        line = lines[i]
        if line == "PLATFORM AND INCLUDED SERVICES":
            break
        head = _1PLAN_TIER.match(lines[i + 1]) if i + 1 < len(lines) else None
        if head:
            # Every page repeats the heading as "<tier>  CONTINUED".
            tier, rate = _1PLAN_CONTINUED.sub("", line), head.group(2) or head.group(3)
            expected.setdefault(tier, {"count": int(head.group(1)), "rate": rate,
                                       "sku": head.group(4)})
            seen.setdefault(tier, {"count": 0, "total": 0.0})
            pending = []
            i += 2
            continue
        sub = _1PLAN_SUBTOTAL.match(line)
        if sub and sub.group(1) in expected and i + 1 < len(lines):
            expected[sub.group(1)]["subtotal"] = _money(lines[i + 1])
            pending = []
            i += 2
            continue
        if _1PLAN_NOISE.match(line) or tier is None:
            i += 1
            continue
        at = _ovrc_at(pending) if _1PLAN_AMOUNT.match(line) else None
        if at is not None:
            # A long OVRC label wraps: its tail is drawn after the OVRC run
            # ("... | Ruth's Chris Steak", "House") and belongs to the label.
            ovrc = " ".join(pending[at:])
            rest = pending[:at]
            address = next((p for p in rest if _1PLAN_ADDRESS.match(p)), "")
            names = [p for p in rest if p != address]
            sub_name, _, label = ovrc.partition("|")
            parts = _1PLAN_ADDRESS.match(address)
            street = normalize_street(parts.group("street")) if parts else ""
            csz = (f"{parts.group('city')}, {parts.group('state')} {parts.group('zip') or ''}".strip()
                   if parts else "")
            subscriber = _OVRC_MARKS.sub("", sub_name).strip()
            label = _OVRC_MARKS.sub("", label).strip()
            if _1PLAN_COVERAGE.match(ovrc):
                ovrc, subscriber = "", _1PLAN_CLIENT_MARKS.sub("", names[0]).strip() if names else ""
            # With no label printed, the location stands in for it, so two
            # sites of one client at one address still get different keys.
            label = label or " ".join(names[1:])
            records.append({
                "SUBSCRIBER": subscriber,
                "LABEL": label,
                "CLIENT": names[0] if names else "",
                "LOCATION": " ".join(names[1:]),
                "STREET": street,
                "CITY_STATE_ZIP": csz,
                "TIER": tier,
                "RATE": f"{_money(line):.2f}",
                "OVRC_ACCOUNT": ovrc.strip(),
                "ACCOUNT": account_key(subscriber, street, csz, label),
            })
            seen[tier]["count"] += 1
            seen[tier]["total"] += _money(line)
            pending = []
            i += 1
            continue
        pending.append(line)
        i += 1

    if not expected:
        raise ValueError("1Plan invoice: no SERVICE DETAIL tiers found")
    for name, want in expected.items():
        got = seen.get(name, {"count": 0, "total": 0.0})
        if got["count"] != want["count"]:
            raise ValueError(f"1Plan invoice: {name} lists {want['count']} services, "
                             f"parsed {got['count']}")
        if "subtotal" in want and abs(got["total"] - want["subtotal"]) > 0.005:
            raise ValueError(f"1Plan invoice: {name} subtotal {want['subtotal']:.2f}, "
                             f"parsed lines sum to {got['total']:.2f}")
    keys = [r["ACCOUNT"] for r in records]
    if len(keys) != len(set(keys)):
        dupes = sorted({k for k in keys if keys.count(k) > 1})
        raise ValueError(f"1Plan invoice: account keys collide: {dupes[:5]}")
    return records


def parse_parasol_invoice(data, spec):
    """Line items from a Parasol invoice PDF.

    Parasol prints no account number, so ACCOUNT is synthesised. It has to be
    stable month to month and unique within one invoice: three households in
    ZIP 23226 whose street line carries no house number collapsed onto a
    single key, and staging keeps one row per key, so two of the three would
    have vanished from an audit whose entire job is finding accounts nobody
    is watching.
    """
    lines = pdftext.lines(data, spec["pdf_probe"])
    if "SERVICE DETAIL" in lines and "1Plan" in lines:
        return parse_parasol_1plan(lines)
    marks = [i for i, l in enumerate(lines) if _PARASOL_ITEM.match(l)]
    records = []
    for n, start in enumerate(marks):
        end = marks[n + 1] if n + 1 < len(marks) else min(start + 12, len(lines))
        tier = _PARASOL_ITEM.match(lines[start]).group(1)
        block = lines[start + 1:end]
        money = [b for b in block if _MONEY.match(b)]
        words = [b for b in block if not _MONEY.match(b)]
        if len(money) < 3 or not words:
            continue                        # not a complete line item

        # The name run is the one carrying the "name | label" separator.
        named = next((w for w in words if "|" in w), words[0])
        name, _, label = named.partition("|")
        # The address runs are whatever sits between the name and the end,
        # with the ZIP-bearing one as city/state/ZIP and the rest as street.
        tail = words[words.index(named) + 1:]
        csz = next((w for w in reversed(tail) if _ZIP.search(w)), "")
        street = normalize_street(" ".join(w for w in tail if w != csz))
        records.append({
            "SUBSCRIBER": _NAME_ICONS.sub("", name).strip(),
            "LABEL": _NAME_ICONS.sub("", label).strip(),
            "STREET": street,
            "CITY_STATE_ZIP": csz.strip(),
            "TIER": tier,
            "RATE": money[1],               # qty, rate, discount, amount
            "ACCOUNT": account_key(_NAME_ICONS.sub("", name), street, csz,
                                   _NAME_ICONS.sub("", label)),
        })
    return records



# Security Central's recurring report is a real table, so it is read from
# pdftext.rows (coordinates) rather than pdftext.lines (draw order) — this
# document draws whole header blocks backwards, and reading it in draw order
# undercounted the roster by 38 customers and lost every yearly rate.
#
# Within a row, cells are still identified by what they hold. The report
# omits empty cells rather than spacing them, so a line missing its Manitou
# CommNo has ten cells where its neighbour has eleven; indexing would read
# the sub-account out of the wrong slot on exactly those rows.
_SC_DATE = re.compile(r"^\d\d/\d\d/\d\d$")
_SC_FRQ = re.compile(r"^\d+[A-Z]$")
_SC_MONEY = re.compile(r"^\d[\d,]*\.\d+$")
_SC_SUB = re.compile(r"^(A\d+)\s+(\d+)$")
_SC_CUSTOMER = re.compile(r"^(\S+)\s\s+(.+)$")
_SC_LABELS = {"Customer No.:", "Monitoring No.:", "Dealer:", "Pmt Mthd:",
              "Bill Price:"}
# Header cells, so a wrapped customer name sharing their baseline can be told
# apart from them.
_SC_HEADING = {
    "Resource", "No.", "Description", "Activatio", "n Date", "Next",
    "Invoice", "Date", "Period", "Start", "Frq", "Monthly", "Amount",
    "Activation", "Pending /", "Req''d", "Disconnect", "Manitou", "CommNo",
    "R/L Trx ID", "Sub Account", "Security Central", "Page",
}


def parse_sc_recurring(data, spec):
    """Recurring resource lines from a Security Central "Customer System
    Recurring" report.

    Grain is one row per resource, not per account: a customer's Monitoring
    line plus any test lines it carries. LINE_KEY is synthesised because the
    report numbers nothing — customer, resource code and sub-account together
    are unique across the document.

    MONTHLY_AMOUNT is taken exactly as printed. The column is the vendor's
    own monthly figure, already divided down for quarterly and yearly
    resources, so converting it again here would divide twice.
    """
    customer = {}
    records = []
    wrapped = False
    for row in pdftext.rows(data, spec["pdf_probe"]):
        if "Customer No.:" in row:
            # Labels and their values alternate, so a value is normally the
            # cell after its label — but only normally. Where the name is long
            # enough to wrap, the report draws the packed customer cell to the
            # LEFT of its own label, and "the cell after Customer No.:" is then
            # the next label along: 11 commercial accounts read their customer
            # number as the string "Monitoring No.:". So the one field with a
            # shape of its own is found by that shape, anywhere in the row.
            at = {c: i for i, c in enumerate(row)}

            def after(label, at=at, row=row):
                i = at.get(label)
                return row[i + 1].strip() if i is not None and i + 1 < len(row) else ""

            packed = next((m for m in (_SC_CUSTOMER.match(c) for c in row) if m), None)
            # Bill Price is the only money on a customer line, so it is found
            # by shape too. The payment method has no shape of its own: it is
            # taken from after its label, and where that lands on the next
            # label instead it is the orphan cell at the far left — the same
            # wrap, the same displacement.
            price = next((c for c in row if _SC_MONEY.match(c)), "")
            method = after("Pmt Mthd:")
            if method in _SC_LABELS or _SC_MONEY.match(method or ""):
                method = next((c for c in row if c not in _SC_LABELS
                               and c is not (packed and packed.group(0))
                               and not _SC_MONEY.match(c)
                               and not _SC_CUSTOMER.match(c)), "")
            customer = {
                "CUSTOMER_NO": packed.group(1) if packed else after("Customer No.:"),
                "SUBSCRIBER": packed.group(2).strip() if packed else "",
                "MONITORING_NO": after("Monitoring No.:"),
                "PMT_METHOD": method if "Pmt Mthd:" in row else "",
                "BILL_PRICE": price,
            }
            wrapped = True
            continue

        # The tail of a wrapped name is drawn on its own line directly after
        # the customer line ("CARTER'S GROVE MAINTENANCE" / "BUILDING").
        # Rejoined so the subscriber name is whole, which is what the audit
        # matches customers on.
        if wrapped:
            wrapped = False
            if customer and len(row) == 1 and row[0] not in _SC_HEADING:
                # The payment method wraps the same way ("BANK-" / "DRAFT"),
                # and it is drawn on the same following line as a wrapped
                # name would be. The hyphen it breaks on is what tells them
                # apart; without this, three customers are named "... DRAFT".
                if customer["PMT_METHOD"].endswith("-"):
                    customer["PMT_METHOD"] += row[0]
                else:
                    customer["SUBSCRIBER"] = f"{customer['SUBSCRIBER']} {row[0]}".strip()
                continue

        dates = [c for c in row if _SC_DATE.match(c)]
        frq = next((c for c in row if _SC_FRQ.match(c)), None)
        if len(dates) < 3 or frq is None or not customer:
            continue
        # The amount is the money cell after the frequency; a customer's Bill
        # Price is money too, but it sits on the customer line, not here.
        money = [c for c in row[row.index(frq) + 1:] if _SC_MONEY.match(c)]
        sub = next((_SC_SUB.match(c) for c in row if _SC_SUB.match(c)), None)
        if not money:
            continue
        record = dict(customer)
        record.update({
            "RESOURCE": row[0],
            "DESCRIPTION": row[1] if len(row) > 1 else "",
            "ACTIVATED": dates[0],
            "NEXT_INVOICE": dates[1],
            "NEXT_PERIOD_START": dates[2],
            "FRQ": frq,
            "MONTHLY_AMOUNT": money[0].replace(",", ""),
            # Hyphenated to match the account number the roster and the weekly
            # feed both key on (A1651-1523); the report prints it with a space.
            "ACCOUNT": f"{sub.group(1)}-{sub.group(2)}" if sub else "",
        })
        record["LINE_KEY"] = "-".join(filter(None, [
            record["CUSTOMER_NO"], record["RESOURCE"], record["ACCOUNT"]]))
        records.append(record)
    return records


_LEADING_NUMBER = re.compile(r"^\s*\d+\s")
# Greedy prefix so this lands on the LAST house-number-shaped token:
# "and 351 6802 Paragon Pl" must yield "6802 Paragon Pl", not "351 ...".
_EMBEDDED_ADDRESS = re.compile(r".*\b(\d+\s+[A-Za-z].*)$")
_TRAILING_NUMBER = re.compile(r"^(.*?)[\s,]+(\d+)\s*$")


def normalize_street(street):
    """Put the house number at the front of a Parasol street line.

    Two variants show up, and both cost a match if left alone — the audit
    keys on house number + street + ZIP, so an address without a leading
    number simply never matches:

    "Longfield Road 629"  -> "629 Longfield Road"
        Parasol stores some addresses number-last. Verified against a
        household that also appears in the Security Central roster as
        "629 Longfield Rd", so the reversal recovers the real address rather
        than inventing one.

    "and 351 6802 Paragon Pl" -> "6802 Paragon Pl"
        A long commercial name wraps onto a second run and lands in front of
        the address. Taking the text from the first house-number-shaped token
        drops the fragment.

    A street with no number anywhere is returned unchanged: it will not match,
    which is the honest outcome, and it stays visible in the audit as an
    account we are billed for.
    """
    street = (street or "").strip()
    if not street or _LEADING_NUMBER.match(street):
        return street
    embedded = _EMBEDDED_ADDRESS.search(street)
    if embedded:
        return embedded.group(1).strip()
    trailing = _TRAILING_NUMBER.match(street)
    if trailing:
        return f"{trailing.group(2)} {trailing.group(1).strip()}"
    return street


def account_key(name, street, city_state_zip, label):
    """A stable id for an account the vendor never numbered.

    Built from subscriber name, street and ZIP rather than address alone:
    address alone is not unique here, and a duplicate key silently drops an
    account. The name makes it unique in practice; the cost is that a
    renamed customer reads as a new account, which is visible in the audit
    rather than hidden.
    """
    def norm(value, limit):
        return re.sub(r"[^a-z0-9]+", "", (value or "").lower())[:limit]

    zip5 = _ZIP.search(city_state_zip or "")
    return "-".join(filter(None, [
        norm(name, 16),
        norm(street, 16),
        zip5.group(0) if zip5 else "",
        norm(label, 8),
    ])) or "unkeyed"


def _col_index(ref):
    """'BC7' -> 54 (zero-based column index)."""
    m = re.match(r"[A-Z]+", ref or "")
    if not m:
        return None
    idx = 0
    for ch in m.group(0):
        idx = idx * 26 + (ord(ch) - 64)
    return idx - 1


def xlsx_rows(data):
    """Rows of the first worksheet, in column order. Bytes in, lists out."""
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")):
                shared.append("".join(t.text or "" for t in si.iter(f"{NS}t")))
        sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))
        for row in sheet.iter(f"{NS}row"):
            cells = {}
            for c in row.iter(f"{NS}c"):
                idx = _col_index(c.get("r", ""))
                if idx is None:
                    continue
                v = c.find(f"{NS}v")
                inline = c.find(f"{NS}is")
                if c.get("t") == "s" and v is not None:
                    value = shared[int(v.text)]
                elif inline is not None:
                    value = "".join(t.text or "" for t in inline.iter(f"{NS}t"))
                else:
                    value = v.text if v is not None else None
                cells[idx] = value
            yield [cells.get(i) for i in range(max(cells) + 1 if cells else 0)]


def csv_rows(data):
    """Rows of a CSV, skipping the `sep=,` preamble some exporters emit.

    Encoding and delimiter are detected rather than assumed. Alarm.com's
    billing export calls itself Excel and is UTF-16 with tab separators,
    while its customer list is plain UTF-8 with commas — same vendor, same
    dealer site. Assuming either one silently produces a single column of
    mojibake per row, which parses without error and lands nothing.
    """
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = data.decode("utf-16", errors="replace")
    else:
        text = data.decode("utf-8-sig", errors="replace")
    # The first line that has any separator in it decides, so a preamble
    # ("Data as of 8/31/2026") does not get a vote.
    delimiter = ","
    for line in text.split("\n", 50)[:50]:
        if "\t" in line or "," in line:
            delimiter = "\t" if line.count("\t") > line.count(",") else ","
            break
    for row in csv.reader(io.StringIO(text), delimiter=delimiter):
        if len(row) == 1 and row[0].lower().startswith("sep="):
            continue
        yield row


def parse(data, filename, fmt_key):
    """Export bytes -> list of dicts, per the named format spec.

    Skips blank rows, report separator rows (a single populated cell), and
    trailing summary rows (fewer cells than the format expects).
    """
    spec = FORMATS.get(fmt_key)
    if spec is None:
        raise ValueError(f"unknown vendor report format '{fmt_key}' "
                         f"(known: {', '.join(sorted(FORMATS))})")
    if spec.get("pdf_probe"):
        # Two PDF reports with nothing in common but the file type: Parasol's
        # invoice is a list of line items read in draw order, Security
        # Central's is a table read from coordinates.
        pdf_parser = (parse_sc_recurring if fmt_key == "securitycentral/recurring"
                      else parse_parasol_invoice)
        records = pdf_parser(data, spec)
        return [r for r in records
                if all(re.search(pat, r.get(col, ""))
                       for col, pat in spec.get("require", {}).items())]
    rows = xlsx_rows(data) if filename.lower().endswith(".xlsx") else csv_rows(data)

    header = list(spec["columns"]) if spec["columns"] else None
    records = []
    for raw in rows:
        cells = ["" if v is None else str(v).strip() for v in raw]
        if not any(cells):
            continue
        populated = sum(1 for c in cells if c)
        # Single-cell rows are never data and never a header: they are report
        # separators ("ACCOUNT: A1000-2496") or an export preamble ("Data as
        # of 8/31/2026"). Checked before the header is claimed, or the first
        # preamble line becomes the column names and every record is dropped.
        if populated <= 1:
            continue
        if header is None:                      # first wide row is the header
            header = [c or f"col{i}" for i, c in enumerate(cells)]
            continue
        if spec["columns"] and populated < len(header):
            continue                            # trailing summary row
        record = {header[i]: cells[i]
                  for i in range(min(len(header), len(cells))) if cells[i]}
        if not record:
            continue
        for col, pat in spec.get("clean", {}).items():
            found = re.search(pat, record.get(col, ""))
            if found:
                record[col] = found.group(1).strip()
        name, parts = spec.get("derive_key", (None, ()))
        if name:
            record[name] = "-".join(record.get(c, "").strip() for c in parts)
        for name, (a, b) in spec.get("derive", {}).items():
            left, right = record.get(a, "").strip(), record.get(b, "").strip()
            if left and right:
                record[name] = f"{left}-{right}"
        if any(not re.match(pat, record.get(col, ""))
               for col, pat in spec.get("require", {}).items()):
            continue                            # summary/counts row
        records.append(record)
    return records


def id_column(fmt_key):
    return FORMATS[fmt_key]["id_column"]


def table_name(fmt_key):
    """Landing table under raw_vendor for a format key."""
    return FORMATS[fmt_key]["table"]

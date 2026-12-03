"""QuickBooks query paging when Intuit times a request out — stdlib only.

Intuit ends an Accounting API request that runs too long with a 503 or 504
(45 seconds from 2026-12-15). Asking for the same page again takes just as
long, so a full pull of a big entity would fail every night at the same
spot. The ingest halves the page instead. These tests pin that it does, that
no record is skipped or read twice across the size change, and that anything
that is not a timeout still fails as before.
"""

import re
import unittest
from datetime import datetime, timezone

from pipelines.qbo import ingest


class HTTPError(Exception):
    def __init__(self, status):
        super().__init__(f"{status} Server Error")
        self.response = type("R", (), {"status_code": status})()


class Resp:
    def __init__(self, rows, status=200):
        self.rows, self.status_code, self.text = rows, status, ""
        self.url = "https://quickbooks.api.intuit.com/v3/company/1/query"

    def json(self):
        return {"QueryResponse": {"Invoice": self.rows}}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise HTTPError(self.status_code)


class FakeQBO:
    """A company with `total` invoices that times out any page larger than
    `max_ok` rows. `fail` picks how the timeout surfaces."""

    def __init__(self, total, max_ok=10**9, fail="status"):
        self.total, self.max_ok, self.fail = total, max_ok, fail
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        m = re.search(r"STARTPOSITION (\d+) MAXRESULTS (\d+)", params["query"])
        start, size = int(m.group(1)), int(m.group(2))
        self.calls.append((start, size))
        if size > self.max_ok:
            if self.fail == "retries":
                # What requests raises once the session's retries run out.
                raise RuntimeError(
                    "HTTPSConnectionPool(host='quickbooks.api.intuit.com', port=443): "
                    "Max retries exceeded with url: /v3/company/1/query "
                    "(Caused by ResponseError('too many 504 error responses'))")
            if self.fail == "throttle":
                raise RuntimeError("(Caused by ResponseError('too many 429 error responses'))")
            return Resp([], status=int(self.fail) if self.fail.isdigit() else 504)
        last = min(self.total, start + size - 1)
        return Resp([{"Id": str(i)} for i in range(start, last + 1)])


def fetch(http, since=None, limit=None):
    return ingest.fetch_entity(http, "tok", "1", "Invoice", since, limit)


class TestPaging(unittest.TestCase):
    def test_plain_paging_is_unchanged(self):
        http = FakeQBO(total=2300)
        rows = fetch(http)
        self.assertEqual([r["Id"] for r in rows], [str(i) for i in range(1, 2301)])
        self.assertEqual(http.calls, [(1, 1000), (1001, 1000), (2001, 1000)])

    def test_exact_multiple_ends_on_an_empty_page(self):
        http = FakeQBO(total=2000)
        self.assertEqual(len(fetch(http)), 2000)
        self.assertEqual(http.calls[-1], (2001, 1000))

    def test_since_goes_into_the_query(self):
        seen = []

        class Http(FakeQBO):
            def get(self, url, headers=None, params=None, timeout=None):
                seen.append(params["query"])
                return super().get(url, headers, params, timeout)

        fetch(Http(total=1), since=datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertIn("WHERE MetaData.LastUpdatedTime > '2026-12-01T00:00:00+00:00'", seen[0])


class TestTimeoutHalvesThePage(unittest.TestCase):
    def test_504_halves_until_a_page_fits(self):
        http = FakeQBO(total=600, max_ok=250)
        rows = fetch(http)
        self.assertEqual(http.calls[:3], [(1, 1000), (1, 500), (1, 250)])
        self.assertEqual([r["Id"] for r in rows], [str(i) for i in range(1, 601)])

    def test_smaller_size_is_kept_and_nothing_is_skipped_or_repeated(self):
        http = FakeQBO(total=1100, max_ok=500)
        rows = fetch(http)
        ids = [r["Id"] for r in rows]
        self.assertEqual(ids, [str(i) for i in range(1, 1101)])
        self.assertEqual(http.calls, [(1, 1000), (1, 500), (501, 500), (1001, 500)])

    def test_503_counts_as_a_timeout(self):
        http = FakeQBO(total=10, max_ok=500, fail="503")
        self.assertEqual(len(fetch(http)), 10)

    def test_retries_running_out_on_504_counts_as_a_timeout(self):
        http = FakeQBO(total=10, max_ok=500, fail="retries")
        self.assertEqual(len(fetch(http)), 10)
        self.assertEqual(http.calls, [(1, 1000), (1, 500)])

    def test_limit_still_cuts_the_pull(self):
        http = FakeQBO(total=5000, max_ok=500)
        self.assertEqual(len(fetch(http, limit=20)), 20)

    def test_gives_up_at_the_floor(self):
        http = FakeQBO(total=10, max_ok=0)
        with self.assertRaises(HTTPError):
            fetch(http)
        self.assertEqual(http.calls[-1], (1, ingest.MIN_PAGE_SIZE))
        self.assertEqual(len(http.calls), len(set(http.calls)))


class TestOtherFailuresStillFail(unittest.TestCase):
    def test_a_refusal_is_not_retried_smaller(self):
        for status in ("401", "403", "500"):
            http = FakeQBO(total=10, max_ok=0, fail=status)
            with self.assertRaises(HTTPError):
                fetch(http)
            self.assertEqual(http.calls, [(1, 1000)], status)

    def test_a_rate_limit_is_not_retried_smaller(self):
        http = FakeQBO(total=10, max_ok=0, fail="throttle")
        with self.assertRaises(RuntimeError):
            fetch(http)
        self.assertEqual(http.calls, [(1, 1000)])


if __name__ == "__main__":
    unittest.main()

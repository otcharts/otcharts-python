"""Tests against a real HTTP server on loopback, not a mocked urlopen.

Mocking the transport would test that the code calls the function it calls.
These start a stdlib server that answers the way the real API answers, so the
header, the status handling and the SSE parsing are all genuinely exercised --
and no test touches the network.
"""
import json
import time
import warnings
import os
import threading
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, HTTPServer

import otcharts
from otcharts import client as client_mod
from otcharts import (
    AuthError, Client, HouseBusy, IndicatorNotOpen, IndicatorValue, NotFound,
    NotSupported, OTChartsError, PlanError, QuotaExceeded, TooManyStreams,
)

ROUTES = {}          # path -> (status, headers, body)
DYNAMIC = {}         # path -> f(query dict) -> (status, headers, body); wins over ROUTES
SEEN = {}            # path -> the full request line, query and all
CALLS = []           # every request line, in order


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path, _, query = self.path.partition("?")
        SEEN[path] = self.path
        CALLS.append(self.path)
        if self.headers.get("Authorization") != "Bearer test-key":
            self._send(401, {}, json.dumps({"error": "key refused"}))
            return
        if path in DYNAMIC:
            q = dict(urllib.parse.parse_qsl(query))
            status, headers, body = DYNAMIC[path](q)
        else:
            status, headers, body = ROUTES.get(path, (404, {}, '{"error":"nope"}'))
        self._send(status, headers, body)

    def _send(self, status, headers, body):
        raw = body.encode()
        self.send_response(status)
        for k, v in headers.items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *a):
        pass


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = HTTPServer(("127.0.0.1", 0), Handler)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def client(self, key="test-key"):
        return Client(api_key=key, base_url=f"http://127.0.0.1:{self.port}",
                      timeout=5)


class TestReading(Base):
    def test_candles_parse_in_order(self):
        ROUTES["/v1/candles"] = (200, {}, json.dumps({"candles": [
            {"time": 100, "open": 1.1, "high": 1.2, "low": 1.0, "close": 1.15},
            {"time": 160, "open": 1.15, "high": 1.3, "low": 1.1, "close": 1.25},
        ]}))
        bars = self.client().candles("quotex", "EURUSD_otc")
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0].time, 100)
        self.assertEqual(bars[1].close, 1.25)
        self.assertLess(bars[0].time, bars[1].time, "oldest first")

    def test_venues_lists_every_book(self):
        ROUTES["/v1/venues"] = (200, {}, json.dumps({"venues": [
            {"id": "otc", "open": False}, {"id": "quotex", "open": True},
        ]}))
        vs = self.client().venues()
        self.assertEqual([v.id for v in vs], ["otc", "quotex"])
        self.assertFalse(vs[0].open)
        self.assertTrue(vs[1].open)

    def test_limit_is_checked_before_the_request(self):
        for bad in (0, 5001, -1):
            with self.assertRaises(ValueError):
                self.client().candles("quotex", "EURUSD_otc", limit=bad)


class TestVersion(unittest.TestCase):
    """The version is written in three places and they must agree.

    pyproject.toml is what PyPI publishes, __version__ is what a user prints,
    and USER_AGENT is what our own logs record. 0.3.0 shipped with __version__
    still reading 0.2.0 until this caught it -- and the release workflow's
    guard only compares the TAG against pyproject, so nothing else would have.
    """

    def test_all_three_agree(self):
        import re
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        pyproject = open(os.path.join(root, "pyproject.toml")).read()
        packaged = re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)
        self.assertEqual(otcharts.__version__, packaged, "__init__.py disagrees with pyproject.toml")
        self.assertIn(packaged, client_mod.USER_AGENT, "USER_AGENT disagrees with pyproject.toml")


class TestRefusals(Base):
    """Each refusal must arrive as the exception that says what to DO."""

    def test_bad_key_is_auth_error(self):
        with self.assertRaises(AuthError):
            self.client(key="wrong").venues()

    def test_no_plan_is_plan_error_not_auth_error(self):
        ROUTES["/v1/candles"] = (402, {}, json.dumps(
            {"error": "this account has no data plan"}))
        with self.assertRaises(PlanError):
            self.client().candles("iq", "EURUSD-OTC")

    def test_a_book_the_plan_does_not_open_is_a_plan_error(self):
        """403, not 402 -- and it must land in the same handler.

        Unmapped, it arrived as a bare OTChartsError and slipped past the
        `except PlanError` the README tells people to write.
        """
        ROUTES["/v1/candles"] = (403, {}, json.dumps(
            {"error": "your plan does not open that book"}))
        with self.assertRaises(PlanError):
            self.client().candles("quotex", "EURUSD_otc")

    def test_an_instrument_outside_the_free_tier_is_a_plan_error(self):
        """The refusal a free-tier key meets first, worded as the server words
        it: it names the five instruments that ARE open."""
        ROUTES["/v1/candles"] = (403, {}, json.dumps({"error":
            "the free tier does not open AUDCAD_otc on otc; it opens "
            "EURUSD_otc, GBPUSD_otc, USDJPY_otc, BTCUSD_otc, AUDUSD_otc"}))
        with self.assertRaises(PlanError) as caught:
            self.client().candles("otc", "AUDCAD_otc")
        # The message survives, because it is the part that says what to do.
        self.assertIn("EURUSD_otc", str(caught.exception))
        self.assertEqual(caught.exception.status, 403)

    def test_unknown_symbol_is_not_found(self):
        ROUTES["/v1/candles"] = (404, {}, json.dumps({"error": "no such symbol"}))
        with self.assertRaises(NotFound):
            self.client().candles("iq", "NOPE")

    def test_429_on_a_request_is_quota(self):
        ROUTES["/v1/candles"] = (429, {}, json.dumps({"error": "daily quota spent"}))
        with self.assertRaises(QuotaExceeded):
            self.client().candles("quotex", "EURUSD_otc")

    def test_429_on_a_stream_is_the_accounts_own_stream_limit(self):
        """Same status as the quota case, entirely different fix.

        Collapsing these two into one exception would tell someone holding ten
        streams that they had run out of daily requests.
        """
        ROUTES["/v1/stream"] = (429, {}, json.dumps({"error": "too many streams"}))
        gen = self.client().stream("quotex", "EURUSD_otc", reconnect=False)
        with self.assertRaises(TooManyStreams):
            next(gen)

    def test_503_is_house_busy_and_carries_retry_after(self):
        ROUTES["/v1/stream"] = (503, {"Retry-After": "45"},
                                json.dumps({"error": "house is full"}))
        gen = self.client().stream("quotex", "EURUSD_otc", reconnect=False)
        with self.assertRaises(HouseBusy) as cm:
            next(gen)
        self.assertEqual(cm.exception.retry_after, 45,
                         "must obey the server's delay, not a guess")

    def test_a_missing_key_fails_before_any_request(self):
        with self.assertRaises(AuthError):
            Client(api_key="", base_url="http://127.0.0.1:1")


class TestStream(Base):
    def test_sse_parsing_skips_keepalives_and_junk(self):
        body = (
            ": keepalive\n"                       # comment, holds the connection
            "\n"                                  # blank separator
            'data: {"time":100,"price":1.234}\n'
            "event: ping\n"                       # a field we do not consume
            'data: {"time":160,"price":1.235}\n'
            "data: not json at all\n"             # must not crash the generator
            'data: {"time":220}\n'                # no price, must be skipped
            'data: {"time":280,"price":1.236}\n'
        )
        ROUTES["/v1/stream"] = (200, {"Content-Type": "text/event-stream"}, body)
        ticks = list(self.client().stream("quotex", "EURUSD_otc", reconnect=False))
        self.assertEqual([t.price for t in ticks], [1.234, 1.235, 1.236])
        self.assertEqual(ticks[0].time, 100)

    def test_a_403_stream_is_not_retried_either(self):
        """A locked instrument fails identically forever; reconnecting on it
        is the loop that gets an account rate-limited."""
        ROUTES["/v1/stream"] = (403, {}, json.dumps(
            {"error": "the free tier does not open AUDCAD_otc on otc"}))
        gen = self.client().stream("otc", "AUDCAD_otc", reconnect=True)
        with self.assertRaises(PlanError):
            next(gen)

    def test_reconnect_off_does_not_retry_a_plan_error(self):
        """A 402 will fail identically forever; retrying it is a loop."""
        ROUTES["/v1/stream"] = (402, {}, json.dumps({"error": "no plan"}))
        gen = self.client().stream("quotex", "EURUSD_otc", reconnect=True)
        with self.assertRaises(PlanError):
            next(gen)   # raises even with reconnect ON, rather than spinning


class TestCatalogue(Base):
    """/v1/symbols -- so nobody has to keep their own list of ids."""

    def test_symbols_carry_the_id_and_a_name(self):
        ROUTES["/v1/symbols"] = (200, {}, json.dumps({"venue": "otc", "count": 2, "symbols": [
            {"symbol": "EURUSD_otc", "name": "EUR/USD"},
            {"symbol": "#AAPL_otc", "name": "Apple"},
        ]}))
        got = self.client().symbols("otc")
        self.assertEqual([i.symbol for i in got], ["EURUSD_otc", "#AAPL_otc"])
        self.assertEqual(got[1].name, "Apple")
        self.assertIn("venue=otc", SEEN["/v1/symbols"])

    def test_a_symbol_without_a_name_falls_back_to_its_id(self):
        ROUTES["/v1/symbols"] = (200, {}, json.dumps({"symbols": [{"symbol": "EURUSD"}]}))
        self.assertEqual(self.client().symbols("forex")[0].name, "EURUSD")

    def test_open_payout_and_otc_come_through(self):
        # Quotex on a weekday: the OTC major closed (no payout), an exotic open.
        ROUTES["/v1/symbols"] = (200, {}, json.dumps({"venue": "quotex", "symbols": [
            {"symbol": "EURCAD_otc", "name": "EUR/CAD (OTC)", "payout": None, "isOtc": True, "open": False},
            {"symbol": "ATOUSD_otc", "name": "Cosmos (OTC)", "payout": 90, "isOtc": True, "open": True},
        ]}))
        closed, live = self.client().symbols("quotex")
        self.assertIs(closed.open, False)
        self.assertIsNone(closed.payout)
        self.assertIs(live.open, True)
        self.assertEqual(live.payout, 90.0)
        self.assertIs(live.is_otc, True)
        self.assertEqual([i.symbol for i in self.client().symbols("quotex") if i.open], ["ATOUSD_otc"])

    def test_a_book_that_does_not_say_reads_as_not_known(self):
        # Pocket Option sends open: null; an older server sends no field at all.
        ROUTES["/v1/symbols"] = (200, {}, json.dumps({"symbols": [
            {"symbol": "EURUSD_otc", "name": "EUR/USD OTC", "payout": 92, "isOtc": True, "open": None},
            {"symbol": "GBPUSD_otc", "name": "GBP/USD OTC"},
        ]}))
        po, old = self.client().symbols("otc")
        self.assertIsNone(po.open)
        self.assertEqual(po.payout, 92.0)
        self.assertIsNone(old.open)
        self.assertIsNone(old.payout)
        self.assertIsNone(old.is_otc)

    def test_old_two_field_construction_still_works(self):
        i = otcharts.Instrument("EURUSD", "EURUSD")
        self.assertEqual((i.payout, i.is_otc, i.open), (None, None, None))


class TestUsage(Base):
    """/v1/usage -- the figures a customer otherwise learns by being cut off."""

    BODY = json.dumps({
        "plan": "api_build", "planName": "Build", "expires": 1791138947,
        "books": ["otc"],
        "requests": {"used": 17774, "quota": 25000, "remaining": 7226,
                     "resets": 1788566400, "per": "day"},
        "streams": {"open": 1, "limit": 1, "instrumentsPerStream": 10},
        "keys": 2,
    })
    # The free tier: ONE book, and a quota over a WEEK rather than a day.
    FREE = json.dumps({
        "plan": "api_free", "planName": "Free", "expires": None,
        "books": ["otc"],
        "requests": {"used": 30, "quota": 1500, "remaining": 1470,
                     "resets": 1789948800, "per": "week"},
        "streams": {"open": 0, "limit": 1, "instrumentsPerStream": 5},
        "keys": 1,
    })

    def test_usage_reads_every_figure(self):
        ROUTES["/v1/usage"] = (200, {}, self.BODY)
        u = self.client().usage()
        self.assertEqual((u.plan, u.plan_name), ("api_build", "Build"))
        self.assertEqual((u.used, u.quota, u.remaining), (17774, 25000, 7226))
        self.assertEqual(u.resets, 1788566400)
        self.assertEqual((u.streams_open, u.streams_limit), (1, 1))
        self.assertEqual(u.instruments_per_stream, 10)
        self.assertEqual(u.books, ("otc",))
        self.assertEqual(u.keys, 2)
        self.assertEqual(u.per, "day")
        self.assertEqual(u.quota_per, "25,000 a day")

    def test_the_free_tier_counts_by_the_week(self):
        """1,500 a week and 1,500 a day are very different products.

        A client that prints `quota` without `per` states a number over an
        unstated period, which is how somebody budgets a week's allowance as a
        day's and is refused on the first afternoon.
        """
        ROUTES["/v1/usage"] = (200, {}, self.FREE)
        u = self.client().usage()
        self.assertEqual((u.plan, u.quota, u.per), ("api_free", 1500, "week"))
        self.assertEqual(u.quota_per, "1,500 a week")
        self.assertEqual(u.books, ("otc",), "the free tier opens ONE book")
        self.assertEqual(u.streams_limit, 1)
        self.assertEqual(u.instruments_per_stream, 5)

    def test_a_server_without_per_is_read_as_daily(self):
        """Everything metered before `per` existed was daily, so that is the
        honest default rather than a guess or a crash."""
        body = json.loads(self.BODY)
        del body["requests"]["per"]
        ROUTES["/v1/usage"] = (200, {}, json.dumps(body))
        self.assertEqual(self.client().usage().per, "day")

    def test_desk_reports_no_instrument_ceiling(self):
        """None, not 0 -- Desk carries the whole book on one connection."""
        body = json.loads(self.BODY)
        body["streams"]["instrumentsPerStream"] = None
        ROUTES["/v1/usage"] = (200, {}, json.dumps(body))
        self.assertIsNone(self.client().usage().instruments_per_stream)


class TestMultiSymbolStream(Base):
    """One connection, many instruments -- the difference between following a
    watchlist and exhausting a quota polling it."""

    TWO = ('data: {"time":100,"price":1.1,"symbol":"EURUSD_otc"}\n'
           'data: {"time":101,"price":2.2,"symbol":"GBPUSD_otc"}\n')

    def test_a_list_is_sent_as_one_comma_separated_parameter(self):
        ROUTES["/v1/stream"] = (200, {"Content-Type": "text/event-stream"}, self.TWO)
        list(self.client().stream("otc", ["EURUSD_otc", "GBPUSD_otc"], reconnect=False))
        self.assertIn("symbol=EURUSD_otc%2CGBPUSD_otc", SEEN["/v1/stream"])

    def test_every_tick_carries_its_own_symbol(self):
        ROUTES["/v1/stream"] = (200, {"Content-Type": "text/event-stream"}, self.TWO)
        ticks = list(self.client().stream("otc", ["EURUSD_otc", "GBPUSD_otc"], reconnect=False))
        self.assertEqual([t.symbol for t in ticks], ["EURUSD_otc", "GBPUSD_otc"])

    def test_one_symbol_still_works_as_a_plain_string(self):
        ROUTES["/v1/stream"] = (200, {"Content-Type": "text/event-stream"},
                                'data: {"time":100,"price":1.1}\n')
        ticks = list(self.client().stream("quotex", "EURUSD_otc", reconnect=False))
        self.assertEqual(ticks[0].symbol, "EURUSD_otc",
                         "an unlabelled tick on a single-symbol stream is that symbol")

    def test_an_unlabelled_tick_on_a_multi_stream_is_not_mislabelled(self):
        """Tagging it with the whole comma list would be worse than empty."""
        ROUTES["/v1/stream"] = (200, {"Content-Type": "text/event-stream"},
                                'data: {"time":100,"price":1.1}\n')
        ticks = list(self.client().stream("otc", ["A_otc", "B_otc"], reconnect=False))
        self.assertEqual(ticks[0].symbol, "")

    def test_duplicates_are_dropped_so_they_do_not_spend_a_place(self):
        got = Client._symbol_param(["EURUSD_otc", "EURUSD_otc", "GBPUSD_otc"])
        self.assertEqual(got, "EURUSD_otc,GBPUSD_otc")

    def test_whitespace_and_comma_strings_are_accepted(self):
        self.assertEqual(Client._symbol_param(" EURUSD_otc , GBPUSD_otc "),
                         "EURUSD_otc,GBPUSD_otc")

    def test_nothing_to_subscribe_is_refused_before_the_request(self):
        for empty in ("", "   ", ",", [], [" "]):
            with self.assertRaises(ValueError):
                Client._symbol_param(empty)


class TestPackage(unittest.TestCase):
    def test_version_and_exports(self):
        self.assertRegex(otcharts.__version__, r"^\d+\.\d+\.\d+$")
        for name in ("Client", "Candle", "Tick", "Instrument", "Usage",
                     "AuthError", "HouseBusy"):
            self.assertTrue(hasattr(otcharts, name), name)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestPollingWarning(Base):
    """candles() on a timer says so, in the caller's own console.

    WHY. Asking for the same bars again before the bar can have changed is the
    most common mistake made against this API -- 57 candle requests for every
    stream -- and it is what empties a free allowance in an afternoon. The
    server's refusal, when it finally comes, is read by nobody: the caller is a
    loop. A warning here arrives while there is still something to change.
    """

    def setUp(self):
        ROUTES["/v1/candles"] = (200, {}, json.dumps({"candles": []}))

    def test_asking_again_inside_the_bar_warns(self):
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            otc.candles("otc", "EURUSD_otc", tf=60)   # first ask: nothing to say
            self.assertEqual(len(caught), 0, "one call is not polling")
            otc.candles("otc", "EURUSD_otc", tf=60)   # again, well inside 60s
            self.assertEqual(len(caught), 1)
            said = str(caught[0].message)
        self.assertIn("stream()", said, "it must name the fix")
        self.assertIn("7,200", said, "the arithmetic is the argument")
        self.assertIn("api#stream", said)

    def test_it_points_at_the_callers_line_not_ours(self):
        """A warning attributed to client.py reads as a bug in the library.
        0.5.0 nearly shipped that way when candles() gained a frame."""
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            otc.candles("otc", "EURUSD_otc", tf=60)
            otc.candles("otc", "EURUSD_otc", tf=60)
        self.assertEqual(os.path.basename(caught[0].filename), "test_client.py")

    def test_it_warns_once_not_once_per_call(self):
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for _ in range(50):
                otc.candles("otc", "EURUSD_otc", tf=60)
        self.assertEqual(len(caught), 1, "a loop must not bury its own warning")

    def test_different_instruments_are_not_polling(self):
        """Five instruments fetched once each is the CORRECT first call."""
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for sym in ["EURUSD_otc", "GBPUSD_otc", "USDJPY_otc",
                        "AUDUSD_otc", "BTCUSD_otc"]:
                otc.candles("otc", sym, tf=60)
        self.assertEqual(len(caught), 0, "history for five pairs is not a poll")

    def test_waiting_out_the_bar_is_not_polling(self):
        """Re-asking AFTER the bar closed is legitimate; it returns a new bar."""
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            otc.candles("otc", "EURUSD_otc", tf=1)
            time.sleep(1.05)
            otc.candles("otc", "EURUSD_otc", tf=1)
        self.assertEqual(len(caught), 0, "a closed bar is new data, not a re-ask")


# ── paging back through a book's archive ────────────────────────────────────

def archive(times, cap=None, flag=True):
    """A /v1/candles that pages like the real one.

    Without `before` it answers the live window (the newest `limit` bars).
    With it, the newest `limit` bars STRICTLY older than the anchor, and
    `exhausted: true` when nothing older than that page exists. `cap` trims a
    page the way a venue does whatever `limit` asked for (1,500 on most books,
    500 on Quotex); `flag=False` is a server that never sends `exhausted`.
    """
    def handle(q):
        limit = int(q.get("limit", 300))
        if cap:
            limit = min(limit, cap)
        before = q.get("before")
        pool = [t for t in times if before is None or t < int(before)]
        page = pool[-limit:]
        body = {"candles": [{"time": t, "open": 1.0, "high": 1.0, "low": 1.0,
                             "close": float(t)} for t in page]}
        if before is not None and flag:
            body["exhausted"] = len(pool) <= limit
        return 200, {}, json.dumps(body)
    return handle


class TestBefore(Base):
    """candles(before=) -- the wire, and what is refused before it."""

    def setUp(self):
        DYNAMIC.pop("/v1/candles", None)
        ROUTES["/v1/candles"] = (200, {}, json.dumps({"candles": []}))
        del CALLS[:]

    def test_before_is_sent_as_a_query_parameter(self):
        self.client().candles("otc", "EURUSD_otc", tf=60, limit=20, before=1790000000)
        self.assertIn("before=1790000000", SEEN["/v1/candles"])
        self.assertIn("limit=20", SEEN["/v1/candles"])

    def test_without_before_nothing_new_is_sent(self):
        """0.4.0 code must make exactly the request it always made."""
        self.client().candles("otc", "EURUSD_otc")
        self.assertNotIn("before", SEEN["/v1/candles"])

    def test_a_bad_anchor_is_refused_before_it_spends_a_request(self):
        import datetime
        otc = self.client()
        for bad in (0, -1, "abc", True, datetime.datetime(2026, 9, 22)):
            with self.assertRaises(ValueError, msg=repr(bad)):
                otc.candles("otc", "EURUSD_otc", before=bad)
        self.assertEqual(CALLS, [], "nothing must reach the server")

    def test_a_before_page_is_not_polling(self):
        """Paging asks for bars that were final before the request was made;
        re-asking is a walk, not a poll, and must not trip the warning."""
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            for n in range(20):
                otc.candles("otc", "EURUSD_otc", tf=60, before=1790000000 - 60 * n)
        self.assertEqual(len(caught), 0)


T0 = 1_790_000_000
TIMES = [T0 + 60 * i for i in range(1000)]          # 1,000 minute bars


class TestHistory(Base):
    """history() walks a book back a page at a time, newest first."""

    TIMES = TIMES

    def setUp(self):
        DYNAMIC["/v1/candles"] = archive(self.TIMES)
        del CALLS[:]

    def tearDown(self):
        DYNAMIC.pop("/v1/candles", None)

    def test_it_walks_to_the_beginning_newest_first_without_repeats(self):
        got = list(self.client().history("otc", "EURUSD_otc", tf=60, page=300))
        self.assertEqual([b.time for b in got], list(reversed(self.TIMES)))
        # 300 live, 300, 300, then 100 flagged exhausted: FOUR requests, not a
        # fifth to discover an empty page.
        self.assertEqual(len(CALLS), 4)
        self.assertNotIn("before", CALLS[0], "the first page is the live window")
        self.assertIn("before=%d" % self.TIMES[700], CALLS[1])
        self.assertIn("before=%d" % self.TIMES[100], CALLS[3])

    def test_since_stops_the_walk_and_trims_the_page(self):
        since = self.TIMES[450]
        got = list(self.client().history("otc", "EURUSD_otc", tf=60, since=since, page=300))
        self.assertEqual([b.time for b in got], list(reversed(self.TIMES[450:])))
        self.assertEqual(len(CALLS), 2, "the page that crosses `since` is the last")

    def test_a_bar_at_since_is_included_and_asks_no_further(self):
        since = self.TIMES[400]                       # exactly a page boundary
        got = list(self.client().history("otc", "EURUSD_otc", tf=60, since=since, page=300))
        self.assertEqual(got[-1].time, since)
        self.assertEqual(len(CALLS), 2, "nothing older is wanted, so nothing is asked")

    def test_a_venue_that_trims_the_page_does_not_end_the_walk(self):
        """Quotex answers 500 bars whatever `limit` says; a short page is not
        the end of the archive, only the flag (or an empty page) is."""
        DYNAMIC["/v1/candles"] = archive(self.TIMES, cap=100)
        got = list(self.client().history("otc", "EURUSD_otc", tf=60, page=450))
        self.assertEqual(len(got), 1000)
        self.assertEqual(len(CALLS), 10)

    def test_a_server_without_the_flag_ends_on_an_empty_page(self):
        DYNAMIC["/v1/candles"] = archive(self.TIMES, flag=False)
        got = list(self.client().history("otc", "EURUSD_otc", tf=60, page=250))
        self.assertEqual(len(got), 1000)
        self.assertEqual(len(CALLS), 5, "four pages, then the empty one that says stop")

    def test_before_resumes_a_walk_instead_of_starting_at_the_live_window(self):
        got = list(self.client().history("otc", "EURUSD_otc", tf=60,
                                         before=self.TIMES[200], page=300))
        self.assertEqual([b.time for b in got], list(reversed(self.TIMES[:200])))
        self.assertIn("before=%d" % self.TIMES[200], CALLS[0])

    def test_a_venue_that_ignores_before_cannot_loop_forever(self):
        """The live window again and again, whatever the anchor: the strict
        filter empties the second page and the walk ends."""
        DYNAMIC["/v1/candles"] = lambda q: archive(self.TIMES)({"limit": q.get("limit", 300)})
        got = list(self.client().history("otc", "EURUSD_otc", tf=60, page=300))
        self.assertEqual(len(got), 300)
        self.assertEqual(len(CALLS), 2)

    def test_a_sloppy_anchor_bar_is_dropped_not_yielded_twice(self):
        """IQ once answered the bar AT the anchor as well; strictly older means
        strictly older, whatever the venue sends."""
        base = archive(self.TIMES)
        def sloppy(q):
            status, h, body = base(q)
            d = json.loads(body)
            if "before" in q:
                b = int(q["before"])
                d["candles"].append({"time": b, "open": 1, "high": 1, "low": 1, "close": 1})
            return status, h, json.dumps(d)
        DYNAMIC["/v1/candles"] = sloppy
        got = [b.time for b in self.client().history("otc", "EURUSD_otc", tf=60, page=300)]
        self.assertEqual(got, list(reversed(self.TIMES)))

    def test_an_empty_book_yields_nothing(self):
        DYNAMIC["/v1/candles"] = archive([])
        self.assertEqual(list(self.client().history("otc", "EURUSD_otc")), [])
        self.assertEqual(len(CALLS), 1)

    def test_it_is_not_polling(self):
        otc = self.client()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            otc.candles("otc", "EURUSD_otc", tf=60)
            list(otc.history("otc", "EURUSD_otc", tf=60, page=300))
        self.assertEqual(len(caught), 0, "a walk right after a read is not a poll")

    def test_page_and_since_are_checked_first(self):
        otc = self.client()
        for bad in (0, 5001):
            with self.assertRaises(ValueError):
                next(otc.history("otc", "EURUSD_otc", page=bad))
        with self.assertRaises(ValueError) as caught:
            next(otc.history("otc", "EURUSD_otc", since="yesterday"))
        self.assertIn("since", str(caught.exception), "names the argument that is wrong")
        self.assertEqual(CALLS, [])

    def test_the_free_tier_gets_the_live_window_then_a_plan_error_with_the_link(self):
        """Worded as the server words it, on the page behind the live window."""
        live = archive(self.TIMES)
        def free(q):
            if "before" in q:
                return 403, {}, json.dumps({"error":
                    "before= pages back past the live window, which is part of "
                    "the paid API tiers — Build and up: https://otcharts.com/pricing#api"})
            return live(q)
        DYNAMIC["/v1/candles"] = free
        gen = self.client().history("otc", "EURUSD_otc", tf=60, page=300)
        got = []
        with self.assertRaises(PlanError) as caught:
            for b in gen:
                got.append(b)
        self.assertEqual(len(got), 300, "the live window arrives first")
        self.assertEqual(caught.exception.status, 403)
        self.assertIn("pricing#api", str(caught.exception))

    def test_a_refusal_without_the_link_gains_it(self):
        """The link is the one thing the caller needs from that refusal."""
        DYNAMIC["/v1/candles"] = lambda q: (403, {}, json.dumps({"error": "no"})) \
            if "before" in q else archive(self.TIMES)(q)
        with self.assertRaises(PlanError) as caught:
            list(self.client().history("otc", "EURUSD_otc", tf=60))
        self.assertIn("pricing#api", str(caught.exception))
        self.assertIn("no", str(caught.exception), "the server's own words survive")

    def test_binodex_surfaces_the_servers_refusal(self):
        DYNAMIC["/v1/candles"] = lambda q: (400, {}, json.dumps({"error":
            "binodex keeps no history beyond its live window yet; drop before= to read the window"})) \
            if "before" in q else archive(self.TIMES)(q)
        with self.assertRaises(otcharts.OTChartsError) as caught:
            list(self.client().history("binodex", "EUR/USD-OTC", tf=60))
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("keeps no history", str(caught.exception))


def sse(*events):
    """An SSE body from (name, dict) pairs."""
    return "".join("event: %s\ndata: %s\n\n" % (n, json.dumps(d)) for n, d in events)


class TestIndicatorList(Base):
    BODY = json.dumps({
        "access": "rsi", "access_note": "this key reads RSI.", "volume_note": "vol",
        "indicators": [
            {"id": "rsi", "name": "RSI", "category": "Oscillators", "overlay": False,
             "settings": [{"key": "period", "default": 14, "min": 1, "max": 500, "integer": True}],
             "lines": [{"name": "rsi", "kind": "line"}],
             "served": True, "needs_volume": False, "open": True},
            {"id": "bb", "name": "Bollinger Bands", "category": "Channels & Bands", "overlay": True,
             "settings": [{"key": "period", "default": 20, "min": 1, "max": 500, "integer": True},
                          {"key": "mult", "default": 2, "min": 0.1, "max": 20, "integer": False}],
             "lines": [{"name": "middle", "kind": "line"}, {"name": "upper", "kind": "line"},
                       {"name": "lower", "kind": "line"}],
             "served": True, "needs_volume": False, "open": False},
            {"id": "obv", "name": "OBV", "needs_volume": True, "open": False},
        ]})

    def test_entries_and_access_are_parsed(self):
        ROUTES["/v1/indicators"] = (200, {}, self.BODY)
        found = self.client().indicators()
        self.assertEqual([i.id for i in found], ["rsi", "bb", "obv"])
        self.assertEqual((found.access, found.access_note, found.volume_note),
                         ("rsi", "this key reads RSI.", "vol"))
        rsi, bb, obv = found
        self.assertTrue(rsi.open)
        self.assertFalse(bb.open)
        self.assertTrue(bb.overlay)
        self.assertEqual([l.name for l in bb.lines], ["middle", "upper", "lower"])
        mult = bb.settings[1]
        self.assertEqual((mult.key, mult.default, mult.min, mult.max, mult.integer),
                         ("mult", 2.0, 0.1, 20.0, False))
        self.assertTrue(bb.settings[0].integer)
        self.assertTrue(obv.needs_volume)

    def test_a_bare_answer_still_reads(self):
        ROUTES["/v1/indicators"] = (200, {}, json.dumps({"indicators": []}))
        found = self.client().indicators()
        self.assertEqual(list(found), [])
        self.assertIsNone(found.access)
        self.assertEqual(found.access_note, "")


class TestIndicatorValues(Base):
    def test_rows_parse_and_the_last_one_is_forming(self):
        ROUTES["/v1/indicators/rsi"] = (200, {}, json.dumps({
            "rows": [{"time": 100, "rsi": None},
                     {"time": 160, "rsi": 61},
                     {"time": 220, "rsi": 62.5, "closed": False}],
            "params": {"period": 14}, "lines": ["rsi"]}))
        rows = self.client().indicator("rsi", "otc", "EURUSD_otc")
        self.assertEqual([r.time for r in rows], [100, 160, 220])
        self.assertEqual([r.closed for r in rows], [True, True, False])
        self.assertEqual(rows[0].values, {"rsi": None})
        self.assertEqual(rows[1].values, {"rsi": 61.0})
        self.assertIsInstance(rows[0], IndicatorValue)

    def test_params_become_param_dot_key_and_decimals_survive(self):
        ROUTES["/v1/indicators/bb"] = (200, {}, json.dumps({"rows": [
            {"time": 1, "closed": False, "middle": 1.0, "upper": 1.2, "lower": 0.8}]}))
        rows = self.client().indicator("bb", "forex", "EURUSD", tf=300, limit=50,
                                       period=10, mult=2.5)
        q = dict(urllib.parse.parse_qsl(SEEN["/v1/indicators/bb"].partition("?")[2]))
        self.assertEqual(q, {"venue": "forex", "symbol": "EURUSD", "tf": "300",
                             "limit": "50", "param.period": "10", "param.mult": "2.5"})
        self.assertEqual(set(rows[0].values), {"middle", "upper", "lower"})

    def test_defaults_send_no_params(self):
        ROUTES["/v1/indicators/rsi"] = (200, {}, '{"rows": []}')
        self.assertEqual(self.client().indicator("rsi", "otc", "EURUSD_otc"), [])
        q = SEEN["/v1/indicators/rsi"].partition("?")[2]
        self.assertNotIn("param.", q)
        self.assertIn("tf=60", q)
        self.assertIn("limit=300", q)

    def test_a_server_validation_error_surfaces_with_its_message(self):
        ROUTES["/v1/indicators/rsi"] = (400, {}, json.dumps({"error": "period must be 1-500"}))
        with self.assertRaises(OTChartsError) as cm:
            self.client().indicator("rsi", "otc", "EURUSD_otc", period=0)
        self.assertIn("1-500", str(cm.exception))
        self.assertEqual(cm.exception.status, 400)


class TestIndicatorRefusals(Base):
    def test_a_closed_indicator_is_a_plan_error_carrying_open_and_upgrade(self):
        ROUTES["/v1/indicators/macd"] = (403, {}, json.dumps({
            "error": "macd comes with the Indicators add-on", "indicator": "macd",
            "open": ["rsi"], "upgrade": "https://otcharts.com/pricing#api"}))
        with self.assertRaises(PlanError) as cm:
            self.client().indicator("macd", "otc", "EURUSD_otc")
        e = cm.exception
        self.assertIsInstance(e, IndicatorNotOpen)
        self.assertEqual(e.open, ["rsi"])
        self.assertEqual(e.upgrade, "https://otcharts.com/pricing#api")
        self.assertEqual(e.status, 403)

    def test_an_ordinary_403_has_empty_open_and_no_upgrade(self):
        ROUTES["/v1/candles"] = (403, {}, json.dumps({"error": "your plan does not open that book"}))
        with self.assertRaises(PlanError) as cm:
            self.client().candles("iq", "EURUSD-OTC")
        self.assertNotIsInstance(cm.exception, IndicatorNotOpen)
        self.assertEqual(cm.exception.open, [])
        self.assertIsNone(cm.exception.upgrade)

    def test_a_volume_indicator_without_volume_is_not_supported(self):
        ROUTES["/v1/indicators/obv"] = (422, {}, json.dumps(
            {"error": "obv needs volume and these bars carry none"}))
        with self.assertRaises(NotSupported) as cm:
            self.client().indicator("obv", "quotex", "EURUSD_otc")
        self.assertEqual(cm.exception.status, 422)
        self.assertIn("needs volume", str(cm.exception))
        self.assertNotIsInstance(cm.exception, PlanError)

    def test_neither_refusal_is_retried_on_a_stream(self):
        for status, body, exc in (
                (403, {"error": "no", "indicator": "macd", "open": ["rsi"]}, IndicatorNotOpen),
                (422, {"error": "no volume"}, NotSupported)):
            ROUTES["/v1/indicators/x/stream"] = (status, {}, json.dumps(body))
            before = len(CALLS)
            gen = self.client().indicator_stream("x", "otc", "EURUSD_otc", reconnect=True)
            with self.assertRaises(exc):
                next(gen)
            self.assertEqual(len(CALLS) - before, 1, "must not reopen")


class TestIndicatorStream(Base):
    PATH = "/v1/indicators/rsi/stream"

    def run_stream(self, body, **kw):
        ROUTES[self.PATH] = (200, {"Content-Type": "text/event-stream"}, body)
        return list(self.client().indicator_stream(
            "rsi", "otc", "EURUSD_otc", reconnect=False, **kw))

    def test_values_are_yielded_and_connected_is_not(self):
        out = self.run_stream(sse(
            ("connected", {"indicator": {"id": "rsi"}, "throttle_ms": 1000}),
            ("value", {"time": 100, "closed": True, "rsi": 55.5}),
            ("value", {"time": 160, "closed": False, "rsi": None})))
        self.assertEqual([(v.time, v.closed, v.values) for v in out],
                         [(100, True, {"rsi": 55.5}), (160, False, {"rsi": None})])

    def test_params_and_tf_are_sent(self):
        self.run_stream(sse(("value", {"time": 1, "closed": True, "rsi": 1})),
                        tf=300, period=7)
        q = dict(urllib.parse.parse_qsl(SEEN[self.PATH].partition("?")[2]))
        self.assertEqual(q, {"venue": "otc", "symbol": "EURUSD_otc", "tf": "300",
                             "param.period": "7"})

    def test_dropped_unavailable_and_closed_do_not_stop_it(self):
        out = self.run_stream(sse(
            ("value", {"time": 1, "closed": True, "rsi": 1}),
            ("dropped", {"dropped": ["EURUSD_otc"], "reason": "feed restarting"}),
            ("unavailable", {"reason": "the indicator service is not answering"}),
            ("closed", {"closed": ["EURUSD_otc"], "reason": "closed"}),
            ("value", {"time": 2, "closed": True, "rsi": 2})))
        self.assertEqual([v.time for v in out], [1, 2])

    def test_replaced_ends_it_without_reconnecting(self):
        ROUTES[self.PATH] = (200, {}, sse(
            ("value", {"time": 1, "closed": True, "rsi": 1}),
            ("replaced", {"reason": "a newer stream took this place"}),
            ("value", {"time": 2, "closed": True, "rsi": 2})))
        before = len(CALLS)
        # reconnect=True: if replaced did not stop it, this would reopen forever.
        out = list(self.client().indicator_stream("rsi", "otc", "EURUSD_otc", reconnect=True))
        self.assertEqual([v.time for v in out], [1])
        self.assertEqual(len(CALLS) - before, 1)

    def test_junk_and_keepalives_are_skipped(self):
        body = (": keepalive\n\nevent: value\ndata: nope\n\n"
                + sse(("value", {"time": 5, "closed": True, "rsi": 9})))
        self.assertEqual([v.time for v in self.run_stream(body)], [5])

    def test_house_busy_is_retried_after_the_delay(self):
        calls = {"n": 0}

        def f(q):
            calls["n"] += 1
            if calls["n"] == 1:
                return 503, {"Retry-After": "0"}, json.dumps({"error": "busy"})
            return 200, {}, sse(("value", {"time": 3, "closed": True, "rsi": 3}))
        DYNAMIC[self.PATH] = f
        try:
            gen = self.client().indicator_stream("rsi", "otc", "EURUSD_otc", reconnect=True)
            self.assertEqual(next(gen).time, 3)
            gen.close()
        finally:
            del DYNAMIC[self.PATH]
        self.assertEqual(calls["n"], 2)

    def test_a_clean_end_reconnects_when_asked(self):
        calls = {"n": 0}

        def f(q):
            calls["n"] += 1
            return 200, {}, sse(("value", {"time": calls["n"], "closed": True, "rsi": 1}))
        DYNAMIC[self.PATH] = f
        try:
            gen = self.client().indicator_stream("rsi", "otc", "EURUSD_otc",
                                                 reconnect=True, max_backoff=0)
            self.assertEqual([next(gen).time, next(gen).time], [1, 2])
            gen.close()
        finally:
            del DYNAMIC[self.PATH]


class TestUsageByBook(Base):
    def test_per_book_numbers_and_none_for_no_limit(self):
        ROUTES["/v1/usage"] = (200, {}, json.dumps({
            "plan": "api_lite", "planName": "Lite", "books": ["otc"],
            "requests": {"used": 1, "quota": 10, "remaining": 9, "resets": 5, "per": "day"},
            "streams": {"open": 0, "limit": 1, "instrumentsPerStream": 5,
                        "instrumentsPerStreamByBook": {"otc": 5, "quotex": 5, "forex": 1, "desk": None}},
            "keys": 1}))
        u = self.client().usage()
        self.assertEqual(u.instruments_per_stream_by_book,
                         {"otc": 5, "quotex": 5, "forex": 1, "desk": None})
        self.assertEqual(u.instruments_per_stream, 5)
        hash(u)   # still hashable

    def test_an_older_server_reads_as_empty(self):
        ROUTES["/v1/usage"] = (200, {}, TestUsage.BODY)
        u = self.client().usage()
        self.assertEqual(u.instruments_per_stream_by_book, {})
        self.assertEqual(u.instruments_per_stream, 10)


class TestNamedEventsOnPlainStream(Base):
    def test_stream_still_reads_ticks_with_event_lines(self):
        ROUTES["/v1/stream"] = (200, {}, sse(
            ("connected", {"symbols": ["A"]}), ("tick", {"time": 1, "price": 2.5, "symbol": "A"})))
        ticks = list(self.client().stream("forex", "A", reconnect=False))
        self.assertEqual([(t.symbol, t.price) for t in ticks], [("A", 2.5)])

    def test_the_forex_bar_snapshot_is_not_counted_as_a_second_tick(self):
        body = (sse(("connected", {"symbols": ["EURUSD", "GBPUSD"]}),
                    ("tick", {"time": 5, "price": 1.5, "symbol": "EURUSD"}))
                + 'data: {"type":"tick","pair":"EURUSD","time":0,"close":1.5}\n\n'
                + sse(("tick", {"time": 6, "price": 1.3, "symbol": "GBPUSD"})))
        ROUTES["/v1/stream"] = (200, {}, body)
        ticks = list(self.client().stream("forex", ["EURUSD", "GBPUSD"], reconnect=False))
        self.assertEqual([(t.symbol, t.price) for t in ticks],
                         [("EURUSD", 1.5), ("GBPUSD", 1.3)])

"""A small client for the OTCharts data API.

Deliberately depends on nothing outside the standard library. The other clients
in this corner of the ecosystem pull in Selenium, a websocket stack and a
validation library before they read their first price, because they have to log
in as you and drive a real browser past a CAPTCHA. This one talks to an HTTP API
with a bearer token, which needs none of that -- so `pip install otcharts`
installs one package and cannot conflict with anything you already have.

    from otcharts import Client

    otc = Client()                                  # reads OTCHARTS_API_KEY
    bars = otc.candles("quotex", "EURUSD_otc", tf=60, limit=300)
    for bar in otc.history("forex", "EURUSD", tf=60, since=1_756_684_800):
        ...                                         # pages back, newest first
    for tick in otc.stream("quotex", "EURUSD_otc"):
        print(tick.time, tick.price)

This reads market data. It does not place orders, hold positions, or touch a
broker account, and it never asks for broker credentials -- see the README.
"""
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
import warnings
from dataclasses import dataclass, field
from typing import Optional

from .errors import (
    AuthError, HouseBusy, IndicatorNotOpen, NotFound, NotSupported,
    OTChartsError, PlanError, QuotaExceeded, TooManyStreams, TransportError,
)

__all__ = [
    "Client", "Candle", "Instrument", "Tick", "Usage", "Venue",
    "Indicator", "IndicatorList", "IndicatorSetting", "IndicatorLine",
    "IndicatorValue",
]

DEFAULT_BASE = "https://otcharts.com"
USER_AGENT = "otcharts-python/0.8.0 (+https://github.com/otcharts/otcharts-python)"


class _Stop(Exception):
    """Internal: end a stream for good, quietly."""


@dataclass(frozen=True)
class Candle:
    """One recorded bar. `time` is the bar's OPEN, in whole seconds.

    UTC on every book except `otc`: Pocket Option stamps its bars on its own
    clock, two hours ahead of UTC. Subtract 7200 before joining it to anything.
    """
    time: int
    open: float
    high: float
    low: float
    close: float

    @classmethod
    def _from(cls, d):
        return cls(int(d["time"]), float(d["open"]), float(d["high"]),
                   float(d["low"]), float(d["close"]))


@dataclass(frozen=True)
class Tick:
    """One live price. `time` is whole seconds, on the same clock as that
    book's candles: UTC, except Pocket Option (`otc`), two hours ahead."""
    time: int
    price: float
    symbol: str = ""


def _number(v):
    """A JSON number, or None -- never a bool, which Python counts as an int."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _flag(v):
    """A JSON true/false, or None for null or absent."""
    return v if isinstance(v, bool) else None


@dataclass(frozen=True)
class Venue:
    """A book, and whether your plan opens it."""
    id: str
    open: bool


@dataclass(frozen=True)
class Instrument:
    """One tradable thing in a book.

    `symbol` is the exact string candles() and stream() want for THIS book --
    the same pair is EURUSD_otc on Pocket Option, EURUSD-OTC on IQ and
    EUR/USD-OTC on BinoDex, and they are not interchangeable.

    `open` is whether the broker has it open for trading right now, as the
    broker itself reports it, or None where a book does not say (Pocket Option,
    forex). On weekdays Quotex closes the OTC versions of the major pairs: they
    keep printing a price, but nobody can trade them, so skip `open is False`.

    `payout` is the percentage the book pays on a winning contract right now. It
    is None where a book publishes none (forex is the real market), on the free
    tier, and while the instrument is closed -- the figure a broker leaves on a
    closed pair is not one it pays. `is_otc` says whether it is the broker's
    synthetic OTC series rather than a real-market rate.

    The last three default to None, so an older server that does not send them
    reads as "not known" rather than as closed or unpaid.
    """
    symbol: str
    name: str
    payout: Optional[float] = None
    is_otc: Optional[bool] = None
    open: Optional[bool] = None


@dataclass(frozen=True)
class Usage:
    """What your plan allows, and what the current window has spent.

    Every number is the ACCOUNT's, shared across all of its keys: a second key
    does not buy a second allowance.

    `per` IS THE ONE TO READ BEFORE THE OTHERS. The free tier counts by the
    WEEK and every paid plan counts by the day, so `quota` on its own is a
    number over an unstated period -- 1,500 a week and 1,500 a day are very
    different products. It is `"month"` (the free tier), `"week"` (the free
    tier before October 2026) or `"day"`, and defaults to `"day"`
    against a server old enough not to send it.

    `resets` is unix seconds at the moment the window turns over, whichever
    window that is, so you can sleep until it rather than compute a midnight
    that may not be the right boundary. `instruments_per_stream` is None on
    Desk, which carries the whole book on one connection.

    Several pairs per stream work on every book now, and the number can differ
    by book (Lite: 5 on `otc` and `quotex`, 1 elsewhere). `instruments_per_stream_by_book`
    maps a book id to its number, or to None for no limit -- read that one
    before opening a stream. It is `{}` against a server old enough not to send
    it, and `instruments_per_stream` is kept for the same reason.
    """
    plan: str
    plan_name: str
    books: tuple
    used: int
    quota: int
    remaining: int
    resets: int
    per: str
    streams_open: int
    streams_limit: int
    instruments_per_stream: object
    keys: int
    instruments_per_stream_by_book: dict = field(default_factory=dict, hash=False)

    @property
    def quota_per(self):
        """"1,500 a week" — the number and its period, which must not be split."""
        return "{:,} a {}".format(self.quota, self.per)

    @classmethod
    def _from(cls, d):
        req, st = d.get("requests", {}), d.get("streams", {})
        return cls(
            plan=str(d.get("plan", "")),
            plan_name=str(d.get("planName", "")),
            books=tuple(d.get("books", [])),
            used=int(req.get("used", 0)),
            quota=int(req.get("quota", 0)),
            remaining=int(req.get("remaining", 0)),
            resets=int(req.get("resets", 0)),
            # A server from before the weekly free tier sends no `per`, and
            # everything it metered was daily, so that is the honest default.
            per=str(req.get("per") or "day"),
            streams_open=int(st.get("open", 0)),
            streams_limit=int(st.get("limit", 0)),
            instruments_per_stream=st.get("instrumentsPerStream"),
            keys=int(d.get("keys", 0)),
            instruments_per_stream_by_book=dict(
                st.get("instrumentsPerStreamByBook") or {}),
        )


@dataclass(frozen=True)
class IndicatorSetting:
    """One setting an indicator takes, as the server describes it.

    Pass it to indicator() as a keyword named `key`. `integer` says whether it
    must be a whole number (periods) or may be a decimal (multipliers).
    """
    key: str
    default: Optional[float] = None
    min: Optional[float] = None
    max: Optional[float] = None
    integer: bool = False


@dataclass(frozen=True)
class IndicatorLine:
    """One line an indicator draws: its name is the key in IndicatorValue.values."""
    name: str
    kind: str = "line"


@dataclass(frozen=True)
class Indicator:
    """One indicator the server computes.

    `open` is whether THIS key may read it: every key with requests reads RSI;
    the rest need Run, Desk, or the indicators add-on. Asking for one that is
    not open raises IndicatorNotOpen and costs nothing. `needs_volume` marks
    the ones that read the bars' volume, which IQ Option's OTC instruments,
    Quotex OTC and BinoDex do not carry (NotSupported there). `overlay` is
    whether it is drawn over the price (True) or in its own pane. `served` is
    whether the server computes it right now.
    """
    id: str
    name: str
    category: str = ""
    overlay: bool = False
    settings: tuple = ()
    lines: tuple = ()
    served: bool = True
    needs_volume: bool = False
    open: bool = True

    @classmethod
    def _from(cls, d):
        return cls(
            id=str(d["id"]),
            name=str(d.get("name", d["id"])),
            category=str(d.get("category", "")),
            overlay=bool(d.get("overlay", False)),
            settings=tuple(
                IndicatorSetting(str(x["key"]), _number(x.get("default")),
                                 _number(x.get("min")), _number(x.get("max")),
                                 bool(x.get("integer", False)))
                for x in d.get("settings", [])),
            lines=tuple(IndicatorLine(str(x["name"]), str(x.get("kind", "line")))
                        for x in d.get("lines", [])),
            served=bool(d.get("served", True)),
            needs_volume=bool(d.get("needs_volume", False)),
            # An older answer without the flag gave no reason to think it shut.
            open=bool(d.get("open", True)),
        )


class IndicatorList(list):
    """What indicators() returns: a plain list of Indicator, plus what the
    server said about the key.

    `access` is "all" or "rsi" (None if the server did not say) -- which
    indicators THIS key reads. `access_note` says why and how to widen it, and
    `volume_note` explains the needs_volume indicators; both are "" when absent.

        found = otc.indicators()
        print(found.access, found.access_note)
        readable = [i.id for i in found if i.open]
    """
    access = None
    access_note = ""
    volume_note = ""


@dataclass(frozen=True)
class IndicatorValue:
    """One indicator reading. `time` is the candle's open, in whole seconds, on
    the same clock as that book's candles (UTC, except `otc`: two hours ahead).

    `values` maps each line's name to a float, or to None where the indicator
    has no number yet (its warm-up, or a gap). Single-line indicators have one
    key, the indicator's own name (RSI: "rsi"); Bollinger has "middle", "upper"
    and "lower". `closed` is True for a finished candle -- a final value -- and
    False for the one still forming, which will be replaced by the next value
    with the same `time`.
    """
    time: int
    closed: bool
    values: dict

    @classmethod
    def _from(cls, d):
        return cls(int(d.get("time", 0)),
                   # Only the newest row of a values call carries `closed`;
                   # every row before it is a finished candle.
                   d["closed"] if isinstance(d.get("closed"), bool) else True,
                   {k: _number(v) for k, v in d.items()
                    if k not in ("time", "closed")})


class Client:
    """Talks to the OTCharts data API.

    The key is read from OTCHARTS_API_KEY when not passed, so it never has to
    appear in the source of whatever you are building.
    """

    def __init__(self, api_key=None, base_url=DEFAULT_BASE, timeout=30):
        key = api_key or os.environ.get("OTCHARTS_API_KEY", "")
        if not key:
            raise AuthError(
                "no API key: pass api_key= or set OTCHARTS_API_KEY. "
                "Make one at https://otcharts.com/account.html")
        self.api_key = key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        # When each (venue, symbol, tf) was last asked for, so candles() can
        # notice it is being polled. Bounded by the number of instruments a
        # caller actually uses, which a plan caps anyway.
        self._last_candles = {}
        self._warned_polling = False

    # ── plumbing ───────────────────────────────────────────────────────────
    def _request(self, path, params=None, stream=False):
        url = self.base_url + path
        if params:
            url += "?" + urllib.parse.urlencode(params)
        req = urllib.request.Request(url, headers={
            "Authorization": "Bearer " + self.api_key,
            "User-Agent": USER_AGENT,
            "Accept": "text/event-stream" if stream else "application/json",
        })
        try:
            return urllib.request.urlopen(req, timeout=None if stream else self.timeout)
        except urllib.error.HTTPError as e:
            raise self._refusal(e, stream) from None
        except (urllib.error.URLError, OSError) as e:
            raise TransportError(f"could not reach {self.base_url}: {e}") from None

    @staticmethod
    def _refusal(e, stream):
        """Turn an HTTP status into the exception that says what to DO."""
        try:
            body = e.read().decode("utf-8", "replace")
        except Exception:
            body = ""
        parsed = {}
        try:
            parsed = json.loads(body)
            if not isinstance(parsed, dict):
                parsed = {}
            msg = parsed.get("error") or body
        except Exception:
            msg = body
        s = e.code
        if s == 401:
            return AuthError(msg or "key refused", s, body)
        if s in (402, 403):
            # Both mean the same thing to a caller and want the same handler:
            # the key is fine, the plan does not open what was asked for. 402
            # is "no data plan at all"; 403 is a book your plan does not carry,
            # or -- on the free tier -- an instrument outside its five. Left
            # unmapped, 403 arrived as a bare OTChartsError and slipped past
            # the `except PlanError` the README tells people to write, which is
            # the refusal a free-tier key meets first.
            extra = dict(open=parsed.get("open") if isinstance(parsed.get("open"), list) else None,
                         upgrade=parsed.get("upgrade") if isinstance(parsed.get("upgrade"), str) else None)
            if s == 403 and parsed.get("indicator"):
                # An indicator the plan does not open: the body names it and
                # lists what IS open. Said as its own kind of PlanError.
                return IndicatorNotOpen(msg or "your plan does not open this indicator",
                                        s, body, **extra)
            return PlanError(msg or "your plan does not open this", s, body, **extra)
        if s == 422:
            return NotSupported(msg or "not supported on this book", s, body)
        if s == 404:
            return NotFound(msg or "no such venue or symbol", s, body)
        if s == 429:
            # Same status, two different problems. On a stream it means the
            # account is at its own concurrent-stream limit; elsewhere it means
            # the request quota for the window is spent. Telling them apart is the whole
            # reason this function exists.
            cls = TooManyStreams if stream else QuotaExceeded
            return cls(msg or "limit reached", s, body)
        if s == 503:
            try:
                wait = int(e.headers.get("Retry-After") or 30)
            except (TypeError, ValueError):
                wait = 30
            return HouseBusy(msg or "the service is at its stream ceiling",
                             s, body, retry_after=wait)
        return OTChartsError(msg or f"HTTP {s}", s, body)

    # ── endpoints ──────────────────────────────────────────────────────────
    def venues(self):
        """Every book, and whether your plan opens it.

        All seven are always listed whatever you hold -- a short list could not
        tell a plan limit from a missing feature.
        """
        with self._request("/v1/venues") as r:
            data = json.loads(r.read().decode())
        return [Venue(v["id"], bool(v.get("open"))) for v in data.get("venues", [])]

    def symbols(self, venue):
        """Every instrument a book lists right now.

        Use this instead of keeping your own list. A book drops instruments it
        stops quoting, and a hand-written list goes stale silently -- the first
        thing you notice is an empty response for a pair that was delisted
        weeks ago. Costs one request, like any other call.
        """
        with self._request("/v1/symbols", {"venue": venue}) as r:
            data = json.loads(r.read().decode())
        return [Instrument(str(i["symbol"]), str(i.get("name", i["symbol"])),
                           payout=_number(i.get("payout")),
                           is_otc=_flag(i.get("isOtc")),
                           open=_flag(i.get("open")))
                for i in data.get("symbols", [])]

    def usage(self):
        """Your plan, and what today has spent against it.

        FREE: this call does not count against the quota it reports, so a loop
        may check it as often as it likes. Charging for the question would make
        the answer wrong as it was given.

            u = otc.usage()
            if u.remaining < 500:
                time.sleep(u.resets - time.time())
        """
        with self._request("/v1/usage") as r:
            return Usage._from(json.loads(r.read().decode()))

    def candles(self, venue, symbol, tf=60, limit=300, before=None):
        """Recorded bars from the venue's own history, oldest first.

        tf is in seconds; limit is 1-5000. Without `before` this is the live
        window: the newest `limit` bars the book holds right now.

        `before`, a unix time in seconds, pages BACKWARD: the newest `limit`
        bars strictly older than it, out of the venue's archive. Pass the
        oldest `time` you hold and the page before it comes back, so a caller
        walks back by chaining calls -- which is what history() does for you,
        and it also reads the reply's `exhausted` flag, which this method does
        not expose. The clock is the venue's own: Pocket Option (`otc`) stamps
        its bars two hours ahead of UTC, the other books are true UTC. Anchor
        on a `time` the server gave you rather than one you computed and the
        difference never matters.

        Paid API tiers only, Build and up. The free tier reads the live window
        and raises PlanError on `before`, with the pricing link in the message.
        BinoDex keeps no archive yet and refuses `before` with a 400. A page is
        at most 1,500 bars whatever `limit` says (500 on Quotex), so a SHORT
        page is not the end of the archive -- only an empty one is.
        """
        bars, _ = self._page(venue, symbol, tf, limit, before)
        return bars

    def _page(self, venue, symbol, tf, limit, before, note=True):
        """One /v1/candles call -> (bars oldest first, exhausted).

        `exhausted` is only ever true on a `before` page; the live window does
        not carry the flag and reads as False.
        """
        if not 1 <= limit <= 5000:
            raise ValueError("limit must be between 1 and 5000")
        params = {"venue": venue, "symbol": symbol, "tf": tf, "limit": limit}
        if before is not None:
            params["before"] = self._anchor(before)
        elif note:
            # Only the live window can be polled. A `before` page asks for
            # bars that were final before the request was made, so re-asking
            # is a walk, not a poll, and must not trip the warning.
            self._note_candles(venue, symbol, tf)
        with self._request("/v1/candles", params) as r:
            data = json.loads(r.read().decode())
        bars = [Candle._from(c) for c in data.get("candles", [])]
        return bars, bool(data.get("exhausted", False))

    @staticmethod
    def _anchor(before, name="before"):
        """`before` as the server wants it: a positive whole number of seconds.

        Checked here so a bad anchor fails before it spends a request. A
        datetime is refused rather than converted, because a naive one would
        silently be read in local time and land hours out -- pass
        int(dt.timestamp()) and decide the zone yourself.
        """
        if isinstance(before, bool):
            raise ValueError(name + " must be a unix time in seconds")
        try:
            n = int(before)
        except (TypeError, ValueError):
            raise ValueError(
                name + " must be a unix time in whole seconds, on the venue's "
                "clock; for a datetime pass int(dt.timestamp())") from None
        if n <= 0:
            raise ValueError(name + " must be a unix time in seconds")
        return n

    def history(self, venue, symbol, tf=60, since=None, before=None, page=450):
        """Every bar the venue holds, walking BACKWARD a page at a time.

        A generator of Candle, NEWEST FIRST -- it walks backward, so it yields
        backward. `reversed(list(...))` puts them in chronological order:

            bars = list(otc.history("forex", "EURUSD", tf=60, since=1_756_684_800))
            bars.reverse()                              # oldest first

        It starts from the live window, then asks for the `page` bars before
        the oldest one it has seen, and again, until the venue reports that it
        holds nothing older (`exhausted`) or a bar older than `since` arrives.
        `since` is a unix time in seconds on the venue's clock -- Pocket
        Option's runs two hours ahead of UTC, the others are true UTC -- and
        bars older than it are not yielded. Pass `before` (same clock) to start
        from there instead of the live window: that is how a walk that was
        interrupted is resumed, from the oldest `time` it had reached. Nothing
        here retries.

        Every page is one request against the plan's quota. A year of 1-minute
        bars is about 525,600 of them, so roughly 1,170 pages of 450; the
        venues answer up to 1,500 a page (Quotex 500) and trim anything larger,
        so a `page` above the cap costs the same requests as one at it.

        Paid API tiers only, Build and up. On the free tier the live window
        arrives and the first page behind it raises PlanError, whose message
        carries the pricing link. BinoDex keeps no archive yet and refuses to
        page with a 400, which surfaces as OTChartsError with its message.
        """
        if not 1 <= page <= 5000:
            raise ValueError("page must be between 1 and 5000")
        if since is not None:
            since = self._anchor(since, "since")
        anchor = None if before is None else self._anchor(before)
        while True:
            try:
                bars, exhausted = self._page(venue, symbol, tf, page, anchor, note=False)
            except PlanError as e:
                # The server's refusal names the plans and links the pricing
                # page. Should an older server not, the link is the one thing
                # the caller needs, so make sure it is there.
                if anchor is not None and "pricing" not in str(e):
                    raise PlanError(
                        str(e) + " -- paging back past the live window is part "
                        "of the paid API tiers, Build and up: "
                        "https://otcharts.com/pricing#api", e.status, e.body) from None
                raise
            if anchor is not None:
                # Strictly older, even if a venue is sloppy about its anchor.
                # This is also what guarantees the walk ends: every page moves
                # the anchor strictly back, or is empty and stops it.
                bars = [b for b in bars if b.time < anchor]
            if not bars:
                return
            bars.sort(key=lambda b: b.time)
            for b in reversed(bars):
                if since is not None and b.time < since:
                    return
                yield b
            if exhausted or (since is not None and bars[0].time <= since):
                return
            anchor = bars[0].time

    def _note_candles(self, venue, symbol, tf):
        """Say something the first time candles() is used as a live feed.

        WHY THIS IS IN THE LIBRARY. Asking for the same bars on a timer is the
        most common mistake made against this API by a wide margin -- 57 candle
        requests for every stream -- and it is what empties a free allowance in
        an afternoon. The server already refuses clearly when the allowance is
        gone, and the refusal goes unread, because by then the caller is a loop
        and nobody is watching. A warning in the caller's own console arrives
        while there is still something to change.

        The test is not a guess: asking for a tf-second bar again before tf
        seconds have passed cannot return anything new. The newest bar has not
        closed and every older one is already final, so the answer is the
        previous answer.

        Once per client, not once per call -- a loop would otherwise bury the
        message it is trying to deliver.
        """
        if self._warned_polling:
            return
        try:
            tf = int(tf)
        except (TypeError, ValueError):
            return
        if tf <= 0:
            return
        now = time.monotonic()
        key = (venue, str(symbol), tf)
        last = self._last_candles.get(key)
        self._last_candles[key] = now
        if last is None or now - last >= tf:
            return
        self._warned_polling = True
        warnings.warn(
            "otcharts: candles(%r, %r, tf=%d) was called again after %.1fs. "
            "A %d-second bar only changes every %d seconds, so this answer is "
            "the last one. Polling like this is what exhausts a request "
            "allowance: five instruments once a minute is 7,200 requests a day, "
            "while the same five on ONE stream is one request. Use "
            "candles() once for history, then stream() for what follows:\n"
            "    for tick in otc.stream(%r, [%r]):\n"
            "        print(tick.symbol, tick.price)\n"
            "See https://otcharts.com/api#stream"
            % (venue, symbol, tf, now - last, tf, tf, venue, symbol),
            # _note_candles <- _page <- candles <- the caller's line, which is
            # the one the warning must point at, or it reads as our bug.
            stacklevel=4,
        )

    @staticmethod
    def _symbol_param(symbol):
        """One symbol, or several, as the API wants them.

        Accepts a string or any sequence, so both of these work:

            otc.stream("otc", "EURUSD_otc")
            otc.stream("otc", ["EURUSD_otc", "GBPUSD_otc", "XAUUSD_otc"])

        Duplicates are dropped in the order given -- asking for the same pair
        twice would otherwise spend two places against the plan's cap.
        """
        if isinstance(symbol, str):
            parts = symbol.split(",")
        else:
            parts = list(symbol)
        out = []
        for part in parts:
            part = str(part).strip()
            if part and part not in out:
                out.append(part)
        if not out:
            raise ValueError("give at least one symbol")
        return ",".join(out)

    def stream(self, venue, symbol, reconnect=True, max_backoff=60):
        """Live prices, as a generator that yields Tick.

        `symbol` may be ONE instrument or a list of them:

            for tick in otc.stream("otc", ["EURUSD_otc", "GBPUSD_otc"]):
                print(tick.symbol, tick.price)

        One connection carrying ten instruments costs one request and one
        stream slot -- the same as carrying one. That is the difference between
        following a watchlist and exhausting a request quota polling it: fifty
        pairs asked for once a minute is 72,000 requests a day, while fifty
        pairs on one stream is one. Every Tick carries its own `symbol`, so a
        single loop can sort them.

        How many instruments one stream may carry is a property of your plan --
        `usage().instruments_per_stream_by_book[venue]`, or None for no limit.
        Asking for more than that is refused with a message naming the number. Every book
        carries several on one connection, and the number is per plan AND per
        book: Lite 5 on `otc` and `quotex` and 1 elsewhere, Build 10, Run 50,
        Desk the whole book. `usage().instruments_per_stream_by_book` gives
        the number for each book. A BinoDex stream with several pairs updates
        about once a second; a single pair about 2.5 times a second.

        Read the `connected` event's symbol list if you need to know what the
        book actually subscribed you to: an instrument that is not quoting right
        now is dropped rather than held open, so a weekend list of forty may
        come back as twenty-seven. Nothing has failed.

        Reconnection is ON by default and deliberately does NOT retry
        everything. A dropped socket is worth retrying; a revoked key, or a
        book or instrument the plan does not open, will fail identically
        forever, and a client that hammers a 402 or 403 in a loop is a client
        that gets its account limited.
        So only transport failures and HouseBusy are retried -- and HouseBusy is
        retried after the delay the server asked for, not sooner.
        """
        wanted = self._symbol_param(symbol)
        yield from self._keep_open(
            lambda: self._stream_once(venue, wanted), reconnect, max_backoff)

    def _keep_open(self, once, reconnect, max_backoff):
        """Run `once()` -- a generator over one connection -- and reopen it.

        The one reconnection policy, shared by stream() and indicator_stream():
        transport failures and HouseBusy are retried, everything else (a 401,
        402, 403, 404, 422) is raised, because it fails identically forever.
        `once` may raise _Stop to end the stream for good without an error.
        """
        backoff = 1.0
        while True:
            try:
                yield from once()
                if not reconnect:
                    return
                # A clean end of stream still means the feed stopped; pause
                # briefly rather than spin reopening it.
                time.sleep(min(backoff, max_backoff))
                backoff = min(backoff * 2, max_backoff)
            except _Stop:
                return
            except HouseBusy as e:
                if not reconnect:
                    raise
                time.sleep(e.retry_after)
            except TransportError:
                if not reconnect:
                    raise
                time.sleep(min(backoff, max_backoff))
                backoff = min(backoff * 2, max_backoff)

    @staticmethod
    def _events(r):
        """The events of one SSE response as (name, data dict).

        `name` is "message" for an event with no `event:` line. Keepalive
        comments, malformed JSON and non-object data are skipped. Closes the
        response when the generator is closed or finishes.
        """
        name = "message"
        try:
            for raw in r:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    name = "message"          # a blank line ends an event
                    continue
                # Keepalive comments hold the connection open through proxies
                # that kill idle streams; they carry no data.
                if line.startswith(":"):
                    continue
                if line.startswith("event:"):
                    name = line[6:].strip() or "message"
                    continue
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if not payload:
                    continue
                try:
                    d = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(d, dict):
                    yield name, d
        finally:
            r.close()

    def _stream_once(self, venue, wanted):
        r = self._request("/v1/stream", {"venue": venue, "symbol": wanted},
                          stream=True)
        # With several instruments on one connection the caller's parameter is
        # no longer a sensible fallback for an unlabelled tick -- it would tag
        # every price with the whole comma list. A tick without a symbol is
        # only ever a single-symbol stream, so fall back to that and to "" when
        # there is more than one.
        default = wanted if "," not in wanted else ""
        for _, d in self._events(r):
            # The forex feed sends, after each priced tick, a second unnamed
            # event: the forming bar as {"type": "tick", "pair": ..., "close":
            # ...}. It repeats the price that was just yielded, so counting it
            # doubled every tick and, with several pairs, left it unlabelled.
            if d.get("type") == "tick" and "price" not in d:
                continue
            price = d.get("price", d.get("close"))
            if price is None:
                continue
            yield Tick(int(d.get("time", 0)), float(price),
                       str(d.get("symbol", default)))

    # ── indicators ─────────────────────────────────────────────────────────
    @staticmethod
    def _indicator_query(venue, symbol, tf, params, **extra):
        q = {"venue": venue, "symbol": str(symbol), "tf": tf}
        q.update(extra)
        for k, v in params.items():
            # Sent as given: the server knows the range and whether a setting
            # is whole-numbered, and says so better than a copy of it here.
            q["param." + k] = v
        return q

    def indicators(self):
        """Every indicator the server computes, and which ones THIS key reads.

        Returns an IndicatorList: a plain list of Indicator, with `.access`
        ("all", or "rsi" for a key that reads RSI only), `.access_note` (why,
        and how to widen it) and `.volume_note` on it.

            found = otc.indicators()
            print(found.access)                          # "rsi"
            print([i.id for i in found if i.open])       # ['rsi']
            bb = next(i for i in found if i.id == "bb")
            print([(s.key, s.default) for s in bb.settings])

        Costs one request. Read each entry's `settings` for the keywords
        indicator() takes, and `lines` for the keys of IndicatorValue.values.
        """
        with self._request("/v1/indicators") as r:
            data = json.loads(r.read().decode())
        out = IndicatorList(Indicator._from(i) for i in data.get("indicators", []))
        out.access = data.get("access")
        out.access_note = str(data.get("access_note") or "")
        out.volume_note = str(data.get("volume_note") or "")
        return out

    def indicator(self, id, venue, symbol, tf=60, limit=300, **params):
        """An indicator's values over recent candles, oldest first.

        Returns a list of IndicatorValue. Same key, books and instruments as
        candles(); `tf` is in seconds. Settings are keywords, sent as
        `param.<key>=`: periods are whole numbers, multipliers take decimals.

            rsi = otc.indicator("rsi", "otc", "EURUSD_otc", period=14)
            print(rsi[-1].values["rsi"], rsi[-1].closed)

            bb = otc.indicator("bb", "forex", "EURUSD", tf=300, mult=2.5)
            print(bb[-1].values["upper"], bb[-1].values["lower"])

        The newest value is usually the candle still forming (`closed` is
        False); every earlier one is final. The first values of a series can be
        None while the indicator warms up -- the server fetches extra bars to
        cover it. One request, whatever `limit` is. Nothing is validated here:
        a setting out of range, or an unknown one, comes back from the server
        as an OTChartsError with its message.

        RSI is open to every key with requests. Another indicator on a plan
        that does not open it raises IndicatorNotOpen (a PlanError, carrying
        `open` and `upgrade`); a volume indicator on a book without volume
        raises NotSupported. Neither is charged.
        """
        q = self._indicator_query(venue, symbol, tf, params, limit=limit)
        with self._request("/v1/indicators/" + urllib.parse.quote(str(id), safe=""), q) as r:
            data = json.loads(r.read().decode())
        return [IndicatorValue._from(row) for row in data.get("rows", [])]

    def indicator_stream(self, id, venue, symbol, tf=60, reconnect=True,
                         max_backoff=60, **params):
        """An indicator's live values, as a generator that yields IndicatorValue.

            for v in otc.indicator_stream("rsi", "otc", "EURUSD_otc", tf=60):
                print(v.time, v.closed, v.values["rsi"])

        It opens with the newest closed value and the forming one at once. After
        that a forming value arrives at most once a second, and each candle's
        FINAL value (`closed=True`) about two seconds after the candle closes.
        A forming value is replaced by the next with the same `time`; act on
        `closed` values if you need them to stay put. A book can correct a
        candle after it closes (Quotex, minutes later): a final value you
        already have stays what it was, and later values follow the correction.

        Costs one request and one of your plan's live streams, held as long as
        it runs. One instrument, one indicator per stream.

        What it does with the server's other events:

        - `dropped` (the feed is restarting) and `unavailable` (the indicator
          service is down): nothing is yielded and the generator keeps
          listening -- values resume by themselves.
        - `closed` (the broker has closed this instrument): nothing is yielded
          and the stream stays open. Values may keep following the price, but
          the pair cannot be traded; check `Instrument.open` in symbols() if
          you must know.
        - `replaced` (a newer stream from your account took this one's place):
          the generator ENDS and does not reconnect, or two programs would
          keep taking the stream from each other.

        Reconnection is the same as stream(): dropped sockets and HouseBusy are
        retried; a 401, 402, 403 (IndicatorNotOpen) or 422 (NotSupported) is
        raised, never retried. A reconnect repeats the newest values. Pass
        reconnect=False to handle it yourself.
        """
        q = self._indicator_query(venue, symbol, tf, params)
        path = "/v1/indicators/" + urllib.parse.quote(str(id), safe="") + "/stream"

        def once():
            r = self._request(path, q, stream=True)
            for name, d in self._events(r):
                if name == "value":
                    yield IndicatorValue._from(d)
                elif name == "replaced":
                    raise _Stop()
                # connected, dropped, unavailable, closed: informational.

        yield from self._keep_open(once, reconnect, max_backoff)

    # ── convenience ────────────────────────────────────────────────────────
    def dataframe(self, venue, symbol, tf=60, limit=300):
        """The same bars as a pandas DataFrame, indexed by UTC timestamp.

        pandas is an optional extra rather than a dependency: most callers want
        JSON, and forcing a 60MB install on them to read five prices is rude.
        """
        try:
            import pandas as pd
        except ImportError:
            raise OTChartsError(
                "dataframe() needs pandas: pip install 'otcharts[pandas]'") from None
        rows = self.candles(venue, symbol, tf=tf, limit=limit)
        df = pd.DataFrame([vars(c) for c in rows])
        if not df.empty:
            df["time"] = pd.to_datetime(df["time"], unit="s", utc=True)
            df = df.set_index("time")
        return df

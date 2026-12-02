"""One exception per refusal the API can return.

The API distinguishes its refusals carefully -- a 402 is not a 401, and a 503
from the house being full is not a 429 from your own limit -- and a client that
collapses them all into one HTTPError throws that away. The caller who needs to
know whether to buy a bigger plan, wait thirty seconds, or fix their key cannot
tell from a status code they never see.
"""

__all__ = [
    "OTChartsError", "AuthError", "PlanError", "NotFound",
    "QuotaExceeded", "TooManyStreams", "HouseBusy", "TransportError",
    "IndicatorNotOpen", "NotSupported",
]


class OTChartsError(Exception):
    """Base for everything this package raises."""

    def __init__(self, message, status=None, body=None):
        super().__init__(message)
        self.status = status
        self.body = body


class AuthError(OTChartsError):
    """401 -- the key is missing, malformed, revoked, or not a key at all.

    Worth knowing: a password reset revokes every key on the account, so a key
    that worked yesterday and 401s today may simply have been revoked by its
    owner resetting their password.
    """


class PlanError(OTChartsError):
    """402 or 403 -- the key is good; the plan does not open what you asked for.

    Five ways to arrive here, and the server's message says which: the account
    holds no data plan (402), it holds one that does not carry this book (403),
    it is on the free tier and the instrument is outside the five that tier
    opens on each book (403, and the message names the five), it asked to
    page back with `before` from the free tier, which reads the live window
    only (403, and the message links the paid tiers), or it asked for an
    indicator its plan does not open (403; see IndicatorNotOpen). Said apart
    from AuthError on purpose: hunting for a bad key when the key is fine
    wastes an afternoon.

    When the server's refusal says what WOULD be open, it is carried here:
    `open` is a list (empty when the server named none) and `upgrade` is the
    page that sells it, or None.
    """

    def __init__(self, message, status=None, body=None, open=None, upgrade=None):
        super().__init__(message, status, body)
        self.open = list(open) if open else []
        self.upgrade = upgrade


class IndicatorNotOpen(PlanError):
    """403 on an indicator -- your plan does not open THIS one. Nothing was charged.

    Every key with requests reads RSI. Run and Desk read all of them; Lite and
    Build read the rest with the indicators add-on. `open` lists the ids this
    key CAN read (today `["rsi"]`) and `upgrade` is where the add-on is sold:

        try:
            otc.indicator("macd", "otc", "EURUSD_otc")
        except IndicatorNotOpen as e:
            print(e.open)                       # ['rsi']
            vals = otc.indicator(e.open[0], "otc", "EURUSD_otc")

    `indicators()` says the same up front: `Indicator.open` per entry, and
    `.access` on the list. A subclass of PlanError, so an `except PlanError`
    you already have catches it.
    """


class NotSupported(OTChartsError):
    """422 -- the indicator needs volume and this book's bars carry none.

    IQ Option's OTC instruments, Quotex OTC and BinoDex carry no volume, so the
    volume indicators (`Indicator.needs_volume`) are refused there. The key is
    fine and nothing was charged. Pick an indicator whose `needs_volume` is
    False, or read the same indicator on a book that has volume: the real
    market (`forex`), the two live books (`po_live`, `quotex_live`) and Pocket
    Option OTC (`otc`) carry it. Retrying changes nothing, so a stream is not
    reconnected on this.
    """


class NotFound(OTChartsError):
    """404 -- no such venue, or no such symbol on that venue.

    Symbol ids are not portable between books. The same pair is EURUSD_otc on
    Quotex and Pocket Option, EURUSD-OTC on IQ, and EUR/USD-OTC on BinoDex.
    """


class QuotaExceeded(OTChartsError):
    """429 on a request -- the plan's request quota for the window is spent.

    The window is the plan's, not the calendar's: free counts by the WEEK, every
    paid plan by the day. `Usage.per` says which, and `Usage.resets` is when it
    turns over -- sleep until that rather than until midnight.
    """


class TooManyStreams(OTChartsError):
    """429 on a stream -- this ACCOUNT already holds its maximum open streams.

    Your own limit, so closing one of your streams fixes it. Distinct from
    HouseBusy, which is not about you at all.
    """


class HouseBusy(OTChartsError):
    """503 on a stream -- the service as a whole is at its stream ceiling.

    Not your fault and not fixed by upgrading: every customer's streams share
    the same venue sessions, and the total is capped to protect them. Carries
    `retry_after` in seconds.
    """

    def __init__(self, message, status=None, body=None, retry_after=30):
        super().__init__(message, status, body)
        self.retry_after = retry_after


class TransportError(OTChartsError):
    """The request never got an answer -- DNS, TCP, TLS, or a dropped socket."""

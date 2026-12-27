"""One durable rate limit for public FxEmbed traffic across accounts and workers."""

import math
import re
import time
from contextlib import contextmanager
from contextvars import ContextVar
from email.utils import parsedate_to_datetime

from . import official_gate
from .database import connect
from .media import UpstreamError

_monitored = ContextVar("monitor_provider_limit", default=False)
_previous_error = ContextVar("previous_public_request_error", default=None)
DELAYS = (900, 1800, 3600)


class Waiting(Exception):
    """No HTTP attempt was made. Never trigger a fallback or consume a retry."""

    def __init__(self, until):
        super().__init__("Public provider cooling down")
        self.until = until
        self.previous = _previous_error.get()


@contextmanager
def monitor():
    token = _monitored.set(True)
    previous = _previous_error.set(None)
    try:
        yield
    finally:
        _previous_error.reset(previous)
        _monitored.reset(token)


def _reserve(official):
    # The deadline doubles as a single-probe lease. Its exact value is the
    # fence: a late response can never clear a newer cooldown.
    with connect() as db:
        row = db.execute(
            """SELECT retry_at,retry_at>clock_timestamp() AS blocked,
                      clock_timestamp()+interval '30 seconds' AS recheck
               FROM provider_cooldowns WHERE provider='fxembed' FOR UPDATE"""
        ).fetchone()
        if not row:
            return None
        if row["blocked"]:
            raise Waiting(row["retry_at"])
        if not official:
            # A previously leased mirror or a pinned mirror continuation
            # cannot prove that the official server has recovered.
            raise Waiting(row["recheck"])
        return db.execute(
            """UPDATE provider_cooldowns SET retry_at=clock_timestamp()+interval '90 seconds'
               WHERE provider='fxembed' RETURNING retry_at"""
        ).fetchone()["retry_at"]


def _pause(delay, probe):
    # Independent of the job transaction. A manual pause, stale lease, or page
    # parse failure must not roll back a limit that the server already sent.
    with connect() as db:
        db.execute(
            """INSERT INTO provider_cooldowns VALUES ('fxembed',clock_timestamp())
               ON CONFLICT DO NOTHING"""
        )
        row = db.execute(
            """SELECT retry_at,greatest(0,ceil(extract(epoch FROM retry_at-clock_timestamp()))) AS left
               FROM provider_cooldowns WHERE provider='fxembed' FOR UPDATE"""
        ).fetchone()
        if not delay:
            if row["retry_at"] != probe and row["left"] > 0:
                return row["retry_at"], int(row["left"])
            level = db.execute(
                """INSERT INTO provider_limit_state VALUES ('fxembed',1)
                   ON CONFLICT (provider) DO UPDATE SET level=least(provider_limit_state.level+1,3)
                   RETURNING level"""
            ).fetchone()["level"]
            delay = DELAYS[level - 1]
        if row["retry_at"] != probe:
            delay = max(delay, int(row["left"]))
        until = db.execute(
            """UPDATE provider_cooldowns SET retry_at=clock_timestamp()+make_interval(secs=>%s)
               WHERE provider='fxembed' RETURNING retry_at""",
            (delay,),
        ).fetchone()["retry_at"]
        return until, delay


def retry_after(value):
    value = str(value).strip()
    try:
        if value.isdecimal():
            return int(value) if len(value) <= 9 else 0
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def header_delay(status, headers):
    """None means no signal. Zero means a confirmed limit with no usable hint."""
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    delay = retry_after(h.get("retry-after", ""))
    prefixes = ("x-rate-limit-", "x-rate-limit-24hour-", "x-ratelimit-", "ratelimit-")
    if status != 429 and not delay and not any(h.get(k + "remaining") == "0" for k in prefixes):
        return None
    for prefix in prefixes:
        raw = h.get(prefix + "reset", "")
        if raw.isdecimal() and len(raw) <= 13:
            reset = int(raw)
            if prefix != "ratelimit-" or reset >= 1_000_000_000:
                reset = math.ceil((reset / 1000 if len(raw) == 13 else reset) - time.time())
            delay = max(delay, reset)
    return delay


def limited_body(body):
    """Only explicit provider errors. Never match the content of an archived post."""
    if not isinstance(body, dict):
        return False
    if any(str(body.get(name)) == "429" for name in ("code", "status", "statusCode")):
        return True
    if any(
        isinstance(body.get(name), (dict, list))
        for name in ("status", "tweet", "profile", "user", "results", "replies")
    ):
        return False
    errors = body.get("errors")
    rows = [body, body.get("error"), *(errors if isinstance(errors, list) else [])]
    for row in rows:
        if not isinstance(row, dict):
            continue
        if str(row.get("code")) in ("88", "429"):
            return True
        for name in ("message", "error", "reason", "title", "code"):
            value = row.get(name)
            if isinstance(value, str) and re.match(
                r"^(?:too many requests|rate[ _-]?limit(?:[ _-]exceeded|ed)?)(?:$|[.:, !])",
                value.strip(),
                re.I,
            ):
                return True
    return False


class Request:
    """Admit one HTTP request after pacing, then report only its delay."""

    def __init__(self, official):
        self.official = official
        self.durable = _monitored.get()
        self.probe = self.status = None
        self.delay = 0

    def __enter__(self):
        if self.durable:
            self.probe = _reserve(self.official)
        if self.official:
            delay = official_gate.enter()
            if delay > 0:
                if self.durable:
                    until, _ = _pause(delay, self.probe)
                    raise Waiting(until)
                raise UpstreamError(429, delay)
            if self.durable:
                # Another lane can publish a limit during the coordinator round trip.
                try:
                    with connect() as db:
                        row = db.execute(
                            """SELECT retry_at FROM provider_cooldowns WHERE provider='fxembed'
                               AND retry_at>clock_timestamp() AND retry_at IS DISTINCT FROM %s""",
                            (self.probe,),
                        ).fetchone()
                    if row:
                        raise Waiting(row["retry_at"])
                except Exception:
                    official_gate.finish(-1)
                    raise
        return self

    def pause(self, hint):
        if not self.delay:
            self.delay = hint or DELAYS[0]
            if self.durable:
                _, self.delay = _pause(hint, self.probe)

    def headers(self, status, headers):
        self.status = status
        wait = header_delay(status, headers)
        if wait is not None:
            self.pause(wait)

    def body(self, data):
        self.status = self.status or 200
        if limited_body(data):
            raise UpstreamError(
                429, retry_after(data.get("retry_after", data.get("retryAfter", "")))
            )
        code = str(data.get("code", ""))
        if re.fullmatch(r"[1-5][0-9]{2}", code):
            self.status = int(code)

    def __exit__(self, kind, error, tb):
        try:
            if isinstance(error, UpstreamError):
                self.status = error.status
                if error.status == 429 or error.retry_after or self.delay:
                    self.pause(error.retry_after)
                    error.retry_after = self.delay
                    error.limit_recorded = self.durable
            if self.durable:
                # A successful profile lookup does not spend the budget for a blocked
                # first page. A failed request before a blocked fallback does count.
                previous = None
                if not self.delay:
                    if self.status and (self.status == 408 or self.status >= 500):
                        previous = UpstreamError(self.status)
                    elif error and not self.status:
                        previous = error
                _previous_error.set(previous)
            if (
                self.probe
                and not self.delay
                and self.status
                and self.status < 500
                and self.status != 408
            ):
                with connect() as db:
                    db.execute(
                        "DELETE FROM provider_cooldowns WHERE provider='fxembed' AND retry_at=%s",
                        (self.probe,),
                    )
        finally:
            if self.official:
                healthy = self.status and self.status < 500 and self.status != 408
                official_gate.finish(self.delay or (0 if healthy else -1))

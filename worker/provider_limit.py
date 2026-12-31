"""A durable cooldown per public provider, shared across accounts and workers."""

import math
import re
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from threading import Lock

from . import job_lease, official_gate, pool_limits
from .database import connect
from .media import UpstreamError
from .source_registry import MIRROR, OFFICIAL, POOL

_monitored = ContextVar("monitor_provider_limit", default=False)
_previous_error = ContextVar("previous_public_request_error", default=None)

# FxEmbed v2 publishes a per-IP minute window. These delays apply only
# when the server does not give a usable deadline, one level per probe.
# https://docs.fxembed.com/api/introduction/
DELAYS = (60, 120, 300)
_WINDOWS = ("x-rate-limit-", "x-ratelimit-", "ratelimit-", "rate-limit-")


class DenialWindow:
    """Correlate unexplained errors across public authors without writing per request."""

    def __init__(self):
        self.samples = {}
        self.lock = Lock()

    def observe(self, provider, owner, denied, now):
        with self.lock:
            recent = self.samples.setdefault(provider, deque(maxlen=6))
            while recent and now - recent[0][0] > 30:
                recent.popleft()
            if not denied and not recent:
                return False
            recent.append((now, owner if denied else None))
            if denied and len({uid for _, uid in recent if uid}) >= 5:
                recent.clear()
                return True
            return False


_denials = DenialWindow()
_recovered = {}
_recovery_lock = Lock()


def recovery_interval(provider, now):
    """After a whole-provider probe, spread out the first minute of queued work."""
    with _recovery_lock:
        since = _recovered.get(provider)
        if since is None or now < since:
            return 0
        elapsed = now - since
        if elapsed >= 60:
            del _recovered[provider]
            return 0
    return 1 / (4 if elapsed < 15 else 8 if elapsed < 30 else 12)


_owner = ContextVar("public_request_owner", default=None)


def _public_owner(job):
    if not job or job.get("job_type") not in ("timeline", "status"):
        return None
    p = job.get("payload", {})
    if p.get("source") != OFFICIAL or any(k in p for k in (
        "privateUid", "requiresLogin", "loginRequired", "mark", "anchorPostId",
    )):
        return None
    uid = p.get("anchorUserId") or p.get("userId") or p.get("checkpointOwner") or p.get("replyOwnerId")
    handle = p.get("handle") or p.get("replyHandle")
    # Several unknown posts may belong to one inaccessible author.
    return str(uid) if uid else f"@{str(handle).lower()}" if handle else None


class Waiting(Exception):
    """Admission is deferred. A shared provider wait does not consume a job retry."""

    def __init__(self, until, provider=OFFICIAL, *, shared=False):
        super().__init__("Public provider cooling down")
        self.provider = provider
        self.until = until
        self.shared = shared
        self.previous = _previous_error.get()


@contextmanager
def monitor(job=None, *, started=None):
    owner = _owner.set(_public_owner(job))
    token = _monitored.set(True)
    previous = _previous_error.set(None)
    try:
        with job_lease.watch(job, started):
            yield
    finally:
        _previous_error.reset(previous)
        _monitored.reset(token)
        _owner.reset(owner)


def _reserve(provider, route=None):
    # The deadline doubles as a single-probe lease. Its exact value is the
    # fence: a late response can never clear a newer cooldown.
    with job_lease.admission(connect) as db:
        # A short route gate expires on its own. Only an expired, whole-provider
        # incident needs the existing exclusive recovery probe. Keep one round trip.
        scopes = list(pool_limits.keys(route)) if provider == POOL else []
        row = db.execute(
            """SELECT provider,retry_at,retry_at>clock_timestamp() AS blocked
               FROM provider_cooldowns WHERE provider=%s
                  OR (provider=ANY(%s::text[]) AND retry_at>clock_timestamp())
               ORDER BY retry_at DESC LIMIT 1 FOR UPDATE""",
            (provider, scopes),
        ).fetchone()
        if not row:
            return None
        if row["blocked"]:
            raise Waiting(row["retry_at"], provider, shared=True)
        if row["provider"] != provider:
            # A scoped wait can expire while acquiring its row lock. It is
            # never evidence that the entire provider needs a probe.
            return None
        return db.execute(
            """UPDATE provider_cooldowns SET retry_at=clock_timestamp()+interval '90 seconds'
               WHERE provider=%s RETURNING retry_at""",
            (provider,),
        ).fetchone()["retry_at"]


def _hold_for_payload(provider):
    # Stop new admissions immediately when an exhausted response is still
    # streaming. Only this exact lease can be replaced by a shorter body hint.
    with connect() as db:
        hold = db.execute(
            """INSERT INTO provider_cooldowns VALUES (%s,clock_timestamp()+interval '90 seconds')
               ON CONFLICT(provider) DO UPDATE SET retry_at=excluded.retry_at
               WHERE provider_cooldowns.retry_at<=clock_timestamp() RETURNING retry_at""",
            (provider,),
        ).fetchone()
        return hold["retry_at"] if hold else None


def _pause(delay, probe, provider):
    # Independent of the job transaction. A manual pause, stale lease, or page
    # parse failure must not roll back a limit that the server already sent.
    with connect() as db:
        db.execute(
            """INSERT INTO provider_cooldowns VALUES (%s,clock_timestamp())
               ON CONFLICT DO NOTHING""",
            (provider,),
        )
        row = db.execute(
            """SELECT retry_at,greatest(0,ceil(extract(epoch FROM retry_at-clock_timestamp()))) AS left
               FROM provider_cooldowns WHERE provider=%s FOR UPDATE""",
            (provider,),
        ).fetchone()
        if not delay:
            if row["retry_at"] != probe and row["left"] > 0:
                return row["retry_at"], int(row["left"])
            level = db.execute(
                """INSERT INTO provider_limit_state VALUES (%s,1)
                   ON CONFLICT (provider) DO UPDATE SET level=least(provider_limit_state.level+1,3)
                   RETURNING level""",
                (provider,),
            ).fetchone()["level"]
            delay = DELAYS[level - 1]
        if row["retry_at"] != probe:
            delay = max(delay, int(row["left"]))
        until = db.execute(
            """UPDATE provider_cooldowns SET retry_at=clock_timestamp()+make_interval(secs=>%s)
               WHERE provider=%s RETURNING retry_at""",
            (delay, provider),
        ).fetchone()["retry_at"]
        return until, delay


def pacing_wait(delay, provider):
    """A long gap before dispatch belongs to the issuer, not the leased target."""
    if _monitored.get():
        until, _ = _pause(math.ceil(delay), None, provider)
    else:
        until = datetime.now(UTC) + timedelta(seconds=delay)
    return Waiting(until, provider, shared=_monitored.get())


def retry_after(value):
    value = str(value).strip()
    if not value:
        return 0
    try:
        if match := re.fullmatch(r"([0-9]{1,10})(?:\.([0-9]+))?", value):
            # JSON providers can send fractional seconds. Never round down
            # and accidentally retry inside the requested quiet period.
            return int(match[1]) + bool((match[2] or "").strip("0"))
        return max(0, math.ceil(parsedate_to_datetime(value).timestamp() - time.time()))
    except (TypeError, ValueError, OverflowError, OSError):
        return 0


def _number(raw):
    return int(raw) if raw and len(raw) <= 13 and raw.isascii() and raw.isdecimal() else None


def _windows(headers):
    """Pair Remaining and Reset only within the same header family and window."""
    now = time.time()
    for family in _WINDOWS:
        for window in ("", "24hour-", "24h-"):
            prefix = family + window
            left = _number(headers.get(prefix + "remaining"))
            reset = _number(headers.get(prefix + "reset"))
            if not reset and left is None:
                continue
            # Both X-RateLimit-Reset and RateLimit-Reset may carry a delta,
            # a Unix timestamp, or milliseconds in a proxied response.
            if reset and reset >= 1_000_000_000:
                stamp = reset / 1000 if reset >= 1_000_000_000_000 else reset
                reset = max(0, math.ceil(stamp - now))
            yield left, reset or 0, bool(window)


def budget_interval(headers):
    """Seconds per remaining request across positive budgets. Zero means no hint."""
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    return max((reset / left for left, reset, _ in _windows(h) if left and reset), default=0.0)


def _header_limits(status, headers):
    """Return the immediate cooldown and the reset to apply if JSON indicates 429."""
    h = {k.lower(): str(v).strip() for k, v in headers.items()}
    delay = retry_after(h.get("retry-after", ""))
    windows = list(_windows(h))
    exhausted = [reset for left, reset, _ in windows if left == 0]
    if exhausted:
        delay = max(delay, *exhausted)
        return delay, delay
    # A bare reset can clarify a 429. Neither a positive allowance nor an
    # unrelated daily rollover establishes that the long window is exhausted.
    bare_reset = max(
        (reset for left, reset, daily in windows if left is None and not daily), default=0
    )
    hint = max(delay, bare_reset)
    return (hint if status == 429 or delay else None), hint


def header_delay(status, headers):
    """None means no signal. Zero means a confirmed limit with no usable hint."""
    return _header_limits(status, headers)[0]


def _body_delay(data, include_errors):
    rows = [data]
    if include_errors:
        rows.append(data.get("error"))
        if isinstance(data.get("errors"), list):
            rows.extend(data["errors"])
    return max(
        (
            retry_after(row[key])
            for row in rows
            if isinstance(row, dict)
            for key in ("retryAfter", "retry_after", "Retry-After")
            if key in row
        ),
        default=0,
    )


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
                re.IGNORECASE,
            ):
                return True
    return False


def _quota_only(data):
    """Only unambiguous budget envelopes may release the target to other readers."""
    for key, value in data.items():
        if key in ("code", "status", "statusCode", "upstream_status") and str(value) in ("429", "88"):
            continue
        if key in ("message", "error", "title", "reason") and isinstance(value, str) and re.fullmatch(
            r"(?:too many requests|rate[ _-]?limit(?:[ _-]exceeded|ed)?)[ .!]*", value.strip(), re.IGNORECASE
        ):
            continue
        if key == "error" and isinstance(value, dict) and _quota_only(value):
            continue
        if key == "errors" and isinstance(value, list) and all(isinstance(v, dict) and _quota_only(v) for v in value):
            continue
        if key in ("results", "replies") and value == []:
            continue
        return False
    return True


class Request:
    """Admit one HTTP request after pacing, then report only its delay."""

    def __init__(self, official, *, pool=False, node=None):
        self.official = official
        self.provider = node.provider if node else OFFICIAL if official else POOL if pool else MIRROR
        self.durable = _monitored.get()
        self.probe = self.status = None
        self.delay = 0
        self.until = None
        self.exhausted = False
        self.reset_hint = 0
        self.pool_blocked = self.retry_header = False
        self.route = self.scope = None
        self.paced_until = None
        self.page_retry_at = None

    def __enter__(self):
        if self.durable:
            self.probe = _reserve(self.provider, self.route) if self.route else _reserve(self.provider)
        if self.official:
            if self.probe:
                official_gate.invalidate()
            delay = official_gate.enter()
            if delay is None:
                # The preceding reservation already checked this provider. No
                # coordinator or coordination lock intervened on this path.
                return self
            if delay > 0:
                if self.durable:
                    until, _ = _pause(delay, self.probe, self.provider)
                    raise Waiting(until, self.provider, shared=True)
                error = UpstreamError(429, delay)
                error.provider = self.provider
                raise error
            if self.durable:
                # Another lane can publish a limit during the coordinator round trip.
                try:
                    with connect() as db:
                        row = db.execute(
                            """SELECT retry_at FROM provider_cooldowns WHERE provider=%s
                               AND retry_at>clock_timestamp() AND retry_at IS DISTINCT FROM %s""",
                            (self.provider, self.probe),
                        ).fetchone()
                    if row:
                        raise Waiting(row["retry_at"], self.provider, shared=True)
                except Exception:
                    official_gate.finish(-1)
                    raise
        return self

    def pause(self, hint):
        if not self.delay or hint > self.delay:
            self.delay = hint or DELAYS[0]
            if self.durable:
                self.until, self.delay = _pause(hint, None if self.scope else self.probe, self.scope or self.provider)

    def headers(self, status, headers):
        self.status = status
        self.pool_blocked = self.retry_header = any(k.lower() == "retry-after" for k in headers)
        # The JSON payload may itself be the only place a 429 is identified.
        wait, self.reset_hint = _header_limits(status, headers)
        self.exhausted = wait is not None
        if self.provider == POOL and (keys := pool_limits.keys(self.route)):
            info = {k.lower(): str(v).strip() for k, v in headers.items()}
            if info.get("x-fx-pool-scope") == self.route:
                # A new signed continuation can only use its issuer. Keep
                # that delay off the shared route, even when both are present.
                next_ms = info.get("x-fx-pool-next-ms", "")
                if (status == 200 and not self.exhausted and not self.retry_header
                        and re.fullmatch(r"[1-9][0-9]{3,7}", next_ms) and int(next_ms) <= 86_400_000):
                    self.page_retry_at = (math.ceil(time.time() * 1000) + int(next_ms)) / 1000
                if status in (200, 429) and wait and retry_after(info.get("retry-after", "")):
                    self.scope = keys[0]
                elif self.durable and status in (200, 503) and not self.exhausted and not self.retry_header:
                    # Soft backpressure is not an upstream error or a per-post ban.
                    value = info.get("x-fx-pool-pace-ms", "")
                    if re.fullmatch(r"[1-9][0-9]{3,7}", value) and int(value) <= 86_400_000:
                        with connect() as db:
                            self.paced_until = db.execute(
                                """INSERT INTO provider_cooldowns VALUES
                                   (%s,clock_timestamp()+%s*interval '1 millisecond')
                                   ON CONFLICT (provider) DO UPDATE SET
                                   retry_at=greatest(provider_cooldowns.retry_at,excluded.retry_at)
                                   RETURNING retry_at""", (keys[1], int(value)),
                            ).fetchone()["retry_at"]
        if wait:
            self.pause(wait)
        elif self.exhausted and self.durable and not self.probe:
            self.probe = _hold_for_payload(self.provider)

    def quota_error(self, delay):
        error = UpstreamError(429, delay)
        error.provider_only = bool(self.scope) or not self.retry_header
        return error

    def body(self, data):
        self.status = self.status or 200
        if not isinstance(data, dict):
            return
        limited = self.status == 429 or limited_body(data)
        code = str(data.get("code", ""))
        if self.status == 200 and re.fullmatch(r"[1-5][0-9]{2}", code):
            self.status = int(code)
        delay = _body_delay(data, limited or self.status >= 400)
        if limited:
            if not delay and self.status in (200, 429) and _quota_only(data):
                raise self.quota_error(self.reset_hint)
            raise UpstreamError(429, max(delay, self.reset_hint))
        if self.status >= 400 and (delay or self.exhausted):
            raise UpstreamError(self.status, delay)
        if delay:
            self.pause(delay)

    def __exit__(self, kind, error, tb):
        incident = 0
        try:
            # Delay a no-hint backoff decision until after reading the bounded
            # error body so its explicit wait takes precedence over the default.
            if self.exhausted and not self.delay and not getattr(error, "retry_after", 0):
                self.pause(0)
            if isinstance(error, UpstreamError):
                self.status = error.status
                if error.status == 429 or error.retry_after or self.delay:
                    self.pause(error.retry_after)
            if isinstance(error, Exception):
                error.provider = self.provider
                if self.delay:
                    error.retry_after = self.delay
                    error.limit_recorded = self.durable
                    if self.scope and self.status == 429:
                        error.provider_only = True
                    if self.until and getattr(error, "provider_only", False):
                        error.provider_until = self.until
            # A burst across unrelated accounts is a short reader incident.
            # Gate new requests through the existing shared probe. Never tag
            # a denial as a quota response or override explicit target holds.
            owner = _owner.get()
            if self.durable and owner and self.status and not self.delay:
                denied = self.status == 403 and getattr(self, "generic_forbidden", False) and (
                    error is None or isinstance(error, UpstreamError)
                )
                if _denials.observe(self.provider, owner, denied, time.monotonic()):
                    _, incident = _pause(DELAYS[0], self.probe, self.provider)
            if self.durable and (self.provider != POOL or (not error and self.status == 200)):
                # A successful profile lookup does not spend the budget for a blocked
                # first page. A failed request before a blocked fallback does count.
                previous = None
                if not self.delay:
                    if self.status and (self.status == 408 or self.status >= 500):
                        previous = UpstreamError(self.status)
                        previous.provider = self.provider
                    elif error and not self.status:
                        previous = error
                _previous_error.set(previous)
            if (
                self.probe
                and (self.scope or not self.delay)
                and not incident
                and self.status
                # A local capacity response proves the Worker is reachable.
                # A real 5xx must still retain the recovery lease.
                and (self.status < 500 or (
                    self.provider == POOL and self.status == 503 and isinstance(error, Waiting)
                ))
                and self.status != 408
            ):
                with connect() as db:
                    cleared = db.execute(
                        "DELETE FROM provider_cooldowns WHERE provider=%s AND retry_at=%s",
                        (self.provider, self.probe),
                    ).rowcount
                # A route-specific pause, a local busy response or a stale
                # probe must never slow a healthy peer.
                if cleared and not error and self.status == 200 and not self.scope:
                    with _recovery_lock:
                        _recovered[self.provider] = time.monotonic()
        finally:
            if self.official:
                healthy = self.status and self.status < 500 and self.status != 408
                official_gate.finish(self.delay or incident or (0 if healthy else -1))

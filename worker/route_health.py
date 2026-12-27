"""Bound failures shared by distinct accounts without spending waiting jobs' attempts."""

from contextlib import contextmanager
from contextvars import ContextVar

import urllib3

from .database import connect
from .media import UpstreamError

_enabled = ContextVar("monitor_public_timelines", default=False)
DELAYS = (300, 900, 1800, 3600)
_KEY = "source=%s AND route=%s AND pagination=%s"


class Cooling(Exception):
    def __init__(self, until):
        super().__init__("Timeline route cooling")
        self.until = until


@contextmanager
def monitor():
    token = _enabled.set(True)
    try:
        yield
    finally:
        _enabled.reset(token)


def _before(key):
    # Never hold a row lock across a network call. Lease just one probe
    # after a quiet period, with a short expiry if that worker is stopped.
    with connect() as db:
        row = db.execute(
            "SELECT retry_at, retry_at>clock_timestamp() AS cooling FROM timeline_health WHERE "
            + _KEY
            + " FOR UPDATE",
            key,
        ).fetchone()
        if not row:
            return False
        if row["cooling"]:
            raise Cooling(row["retry_at"])
        if row["retry_at"]:
            db.execute(
                "UPDATE timeline_health SET retry_at=clock_timestamp()+interval '90 seconds' WHERE "
                + _KEY,
                key,
            )
        return True


def _failed(key, owner):
    with connect() as db:
        db.execute(
            "INSERT INTO timeline_health(source,route,pagination) VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
            key,
        )
        row = db.execute(
            "SELECT *, last_failure<clock_timestamp()-interval '10 minutes' AS stale "
            "FROM timeline_health WHERE " + _KEY + " FOR UPDATE",
            key,
        ).fetchone()
        level = row["level"]
        owners = [] if not level and row["stale"] else row["owners"]
        if owner not in owners and len(owners) < 3:
            owners.append(owner)
        if level or len(owners) >= 3:
            level = min(level + 1, len(DELAYS))
        delay = DELAYS[level - 1] if level else None
        db.execute(
            """UPDATE timeline_health SET owners=%s,level=%s,
                     last_failure=clock_timestamp(),retry_at=clock_timestamp()+make_interval(secs=>%s)
                     WHERE """
            + _KEY,
            (owners, level, delay, *key),
        )


@contextmanager
def watch(secondary, route, cursor, owner):
    if not _enabled.get():
        yield
        return
    key = ("mirror" if secondary else "official", route, bool(cursor))
    incident = _before(key)
    try:
        yield
    except (UpstreamError, OSError, urllib3.exceptions.HTTPError) as exc:
        if not isinstance(exc, UpstreamError) or (
            not exc.retry_after and (exc.status == 408 or 500 <= exc.status < 600)
        ):
            _failed(key, owner)
        # A caller-specific refusal or provider Retry-After is handled by
        # the normal job logic and does not establish route recovery.
        raise
    else:
        if incident:
            with connect() as db:
                db.execute("DELETE FROM timeline_health WHERE " + _KEY, key)

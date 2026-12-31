"""A short, progress-based lease for public pages only."""

import time
from contextlib import contextmanager
from contextvars import ContextVar

from psycopg import sql

PUBLIC = sql.SQL("""(j.job_type IN ('timeline','status','poll_refresh')
    AND j.payload->>'source'='fxembed'
    AND NOT j.payload ?| ARRAY['privateUid','loginRequired','requiresLogin','mark'])""")
PAGE_SECONDS = 180
OTHER_SECONDS = 900
RENEW_AFTER = 60
DURATION = sql.SQL("make_interval(secs=>CASE WHEN {} THEN {} ELSE {} END)").format(
    PUBLIC, sql.Literal(PAGE_SECONDS), sql.Literal(OTHER_SECONDS)
)

_read = ContextVar("public_dispatch_lease", default=None)


class LostLease(Exception):
    pass


def renew(db, job):
    seconds = PAGE_SECONDS if job.get("_pageLease") else OTHER_SECONDS
    return bool(db.execute(
        """UPDATE jobs SET lease_until=clock_timestamp()+make_interval(secs=>%s) WHERE job_id=%s
        AND state='leased' AND lease_token=%s AND lease_owner=%s AND lease_until>clock_timestamp() RETURNING job_id""",
        (seconds, job["job_id"], job["lease_token"], job["lease_owner"]),
    ).fetchone())


def clock():
    # On suspend, the monotonic clock can stop. Either clock may force a
    # *check*, but only the database decides whether ownership is still valid.
    return time.monotonic(), time.time()


@contextmanager
def watch(job, started):
    token = _read.set((job, started or clock()) if job and job.get("_pageLease") else None)
    try:
        yield
    finally:
        _read.reset(token)


@contextmanager
def admission(connect):
    """Use the existing quota checkout. A wedged reader cannot renew itself."""
    current = _read.get()
    if current:
        job, (before, wall) = current
        now, stamp = clock()
        due = now - before >= RENEW_AFTER or stamp - wall >= RENEW_AFTER or stamp < wall
    with connect() as db:
        if current and due and not renew(db, job):
            raise LostLease()
        yield db
    # If the rate check or its commit failed the renewal was not confirmed.
    if current and due:
        _read.set((job, (now, stamp)))

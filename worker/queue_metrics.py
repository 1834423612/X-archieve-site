"""Aggregate dispatched public reads separately from committed pages and finished jobs."""

import logging
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg import sql
from psycopg.types.json import Jsonb

from .database import connect
from .pool_limits import route_for
from .source_registry import NODE, PUBLIC_LABELS, peers, public_labels

_LISTING = {
    "saved_pages": "savedPages",
    "added": "added",
    "measured_pages": "measuredPages",
    "empty_pages": "emptyPages",
    "duplicate_posts": "duplicates",
    "excluded_posts": "excluded",
}
_NO_LISTING = dict.fromkeys(_LISTING, 0)
_batch = ContextVar("public_queue_metrics", default=None)
_lock = threading.Lock()
_writer = threading.Lock()
_next_flush = 0.0
WINDOW = 15


def buffer():
    return deque(maxlen=512)


_pending = buffer()


class MirrorHealth:
    """Avoid leading with an unhealthy conversation endpoint. Never deny a fallback."""

    def __init__(self):
        self.misses = deque(maxlen=8)
        self.until = 0
        self.lock = threading.Lock()

    def observe(self, ok):
        with self.lock:
            now = time.monotonic()
            if ok:
                self.misses.clear()
                self.until = 0
            else:
                self.misses.append(now)
                if len(self.misses) == self.misses.maxlen and now - self.misses[0] <= 180:
                    self.until = now + 300
                    self.misses.clear()

    def defer_first_read(self):
        with self.lock:
            return time.monotonic() < self.until


_mirror_health = MirrorHealth()


def defer_mirror_first_read():
    return _mirror_health.defer_first_read()


@contextmanager
def track(job):
    """Enter outside the page transaction so a rollback cannot count saved posts."""
    payload = job.get("payload", {})
    samples = []
    public = (
        job.get("job_type") in ("timeline", "status")
        and payload.get("source") == "fxembed"
        and not any(
            k in payload for k in ("privateUid", "loginRequired", "requiresLogin")
        )
    )
    token = _batch.set((job["job_id"], samples) if public else None)
    committed = False
    try:
        yield
        committed = True
    finally:
        _batch.reset(token)
        if samples:
            if not committed:
                for sample in samples:
                    sample.update(_NO_LISTING)
            with _lock:
                _pending.extend(samples)
            flush()


def dispatched(attempt, endpoint, params):
    """Only called immediately before transport, after admission and all waits."""
    if _batch.get() is None or attempt is None or (
        attempt.provider not in PUBLIC_LABELS and not attempt.provider.startswith(NODE)
    ):
        return
    if route := route_for(endpoint, params):
        attempt.metric_route = route


def finished(attempt, ok):
    batch = _batch.get()
    route = getattr(attempt, "metric_route", None)
    if batch is None or route is None:
        return
    job_id, samples = batch
    status = (
        attempt.status
        if type(attempt.status) is int and 100 <= attempt.status < 600
        else None
    )
    label = (public_labels() if attempt.provider.startswith(NODE) else PUBLIC_LABELS).get(attempt.provider)
    if not label:
        return
    if attempt.provider == "fxembed_mirror" and route == "conversation":
        _mirror_health.observe(ok)
    samples.append(
        {
            "job_id": job_id,
            "at": datetime.now(UTC).isoformat(),
            "source": label,
            "route": route,
            "status": status,
            "ok": ok,
            "limited": not ok and (status == 429 or bool(attempt.delay)),
            "pool_wait": (
                not ok and attempt.provider == "fxembed_pool" and status == 503
                and getattr(attempt, "pool_wait", False) is True
            ),
            **_NO_LISTING,
        }
    )


def _last_pool_response():
    batch = _batch.get()
    if batch and batch[1]:
        last = batch[1][-1]
        if last["source"] == "pool" and last["ok"]:
            return last
    return None


def reject_supplement():
    """Optional responses have a second validation step after the origin scope."""
    if last := _last_pool_response():
        last["ok"] = False


def saved_listing(added, *, duplicates=0, excluded=0):
    """Mark just this list's committed delta. Never sum the cumulative pool cursor."""
    last = _last_pool_response()
    if last and last["route"] in ("statuses", "replies", "media", "articles"):
        last.update(
            saved_pages=1,
            added=added,
            measured_pages=1,
            empty_pages=int(added + duplicates + excluded == 0),
            duplicate_posts=duplicates,
            excluded_posts=excluded,
        )


def _merge(table, key):
    return sql.SQL("""
        INSERT INTO {table} AS dst (
            {key},source,requests,failed,limited,saved_pages,added,last_at,last_route,last_status,last_ok,
            measured_pages,empty_pages,duplicate_posts,excluded_posts,pool_waits
        )
        SELECT {key},source,requests,failed,limited,saved_pages,added,last_at,last_route,last_status,last_ok,
            measured_pages,empty_pages,duplicate_posts,excluded_posts,pool_waits
        FROM totals WHERE {key} IS NOT NULL ORDER BY {key},source
        ON CONFLICT ({key},source) DO UPDATE SET
            requests=dst.requests+excluded.requests,
            failed=dst.failed+excluded.failed,
            limited=dst.limited+excluded.limited,
            pool_waits=dst.pool_waits+excluded.pool_waits,
            saved_pages=dst.saved_pages+excluded.saved_pages,
            added=dst.added+excluded.added,
            measured_pages=dst.measured_pages+excluded.measured_pages,
            empty_pages=dst.empty_pages+excluded.empty_pages,
            duplicate_posts=dst.duplicate_posts+excluded.duplicate_posts,
            excluded_posts=dst.excluded_posts+excluded.excluded_posts,
            last_at=greatest(dst.last_at,excluded.last_at),
            last_route=CASE WHEN excluded.last_at>=dst.last_at THEN excluded.last_route ELSE dst.last_route END,
            last_status=CASE WHEN excluded.last_at>=dst.last_at THEN excluded.last_status ELSE dst.last_status END,
            last_ok=CASE WHEN excluded.last_at>=dst.last_at THEN excluded.last_ok ELSE dst.last_ok END
    """).format(table=sql.Identifier(table), key=sql.Identifier(key))


_WRITE = sql.SQL("""
    WITH samples AS (
        SELECT * FROM jsonb_to_recordset(%s) AS s(
            job_id bigint,at timestamptz,source text,route text,status smallint,ok boolean,
            limited boolean,pool_wait boolean,saved_pages int,added int,measured_pages int,empty_pages int,
            duplicate_posts int,excluded_posts int)
    ), totals AS (
        SELECT date_trunc('minute',at) AS minute,job_id,source,
            count(*) requests,count(*) FILTER (WHERE NOT ok) failed,count(*) FILTER (WHERE limited) limited,
            count(*) FILTER (WHERE pool_wait) pool_waits,
            sum(saved_pages) saved_pages,sum(added) added,max(at) last_at,
            sum(measured_pages) measured_pages,sum(empty_pages) empty_pages,
            sum(duplicate_posts) duplicate_posts,sum(excluded_posts) excluded_posts,
            (array_agg(route ORDER BY at DESC))[1] last_route,
            (array_agg(status ORDER BY at DESC))[1] last_status,
            (array_agg(ok ORDER BY at DESC))[1] last_ok
        FROM samples GROUP BY GROUPING SETS ((date_trunc('minute',at),source),(job_id,source))
    ), prune AS (
        DELETE FROM queue_source_minutes WHERE minute<now()-interval '1 day'
    ), minutes AS ({minute_write})
    {job_write}
""").format(
    minute_write=_merge("queue_source_minutes", "minute"),
    job_write=_merge("queue_job_sources", "job_id"),
)


def flush(*, force=False):
    """One short batch across lanes, outside all page transactions and writer fences."""
    global _next_flush
    if not _writer.acquire(blocking=force):
        return
    try:
        with _lock:
            if not _pending or (not force and time.monotonic() < _next_flush):
                return
            _next_flush = time.monotonic() + 3
            samples = list(_pending)
            _pending.clear()
        try:
            with connect() as db:
                db.execute(_WRITE, (Jsonb(samples),))
        except psycopg.Error:
            # Never retry a possibly committed counter increment or fail the archive job.
            logging.getLogger(__name__).warning(
                "Could not persist %d public request metrics", len(samples)
            )
    finally:
        _writer.release()


_READ = """
    WITH bounds AS (
        SELECT date_trunc('minute',statement_timestamp()) - make_interval(mins => %(minutes)s) AS since
    ), protected AS (
        SELECT handle,user_id FROM protected_authors
        UNION ALL
        SELECT handle,user_id FROM remote_accounts WHERE reason='protected' AND resolved_at IS NULL
    ), visible AS (
        SELECT j.job_id,j.created_at,j.updated_at,j.state,
               -- Only classify new work by its creation markers. A running sync
               -- can gain backlog, and a direct post can gain replyRechecks.
               CASE WHEN j.job_type='status' AND j.payload->>'replyQueue'='true' THEN 'replies'
                    WHEN j.job_type='timeline' AND j.payload ? 'recoveryRoute' THEN 'history'
                    WHEN j.job_type='timeline' AND j.payload ?& ARRAY['anchors','userId']
                         AND NOT j.payload ? 'anchorPostId' THEN 'sync'
                    ELSE 'other' END AS origin,
               coalesce(j.payload->>'scope',j.job_id::text)||':fxembed' AS scope
        FROM jobs j CROSS JOIN bounds b
        -- Resolve the same owner as public_job_owner in bulk rather than calling
        -- a scalar SQL function with nested subqueries for each recent task.
        LEFT JOIN posts o ON o.post_id=j.payload->>'id'
        LEFT JOIN targets t ON j.payload->>'id' IS NULL AND t.handle=j.payload->>'handle'
        WHERE j.job_type IN ('timeline','status') AND (j.updated_at>=b.since OR j.job_id=ANY(%(ids)s::bigint[]))
            AND j.payload->>'source'='fxembed'
            AND NOT j.payload ?| ARRAY['privateUid','requiresLogin','loginRequired','retiredReason']
            AND coalesce(j.last_error_code,'') NOT IN ('merged_sweep','profile_protected','post_protected',
                'profile_login_required','post_login_required')
            AND NOT EXISTS (SELECT FROM protected a WHERE a.user_id=coalesce(
                j.payload->>'anchorUserId',j.payload->>'userId',j.payload->>'checkpointOwner',
                o.author_user_id,t.user_id))
            AND NOT EXISTS (SELECT FROM protected a
                            WHERE a.handle=lower(coalesce(j.payload->>'handle',j.payload->>'replyHandle')))
            AND NOT EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=j.payload->>'id')
            AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=j.payload->>'id'
                            AND r.reason='restricted' AND r.resolved_at IS NULL)
            AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=j.payload->>'id')
    ), recent AS (
        SELECT j.created_at,j.updated_at,j.origin,
            j.state='succeeded' AND NOT coalesce(
                p.state IN ('media_only','posts_only','partial_scan') OR p.reply_state='partial'
                OR (p.reply_state='status_only' AND p.reported_replies IS DISTINCT FROM 0),false
            ) AS complete
        FROM visible j CROSS JOIN bounds b
        LEFT JOIN source_progress p ON j.state='succeeded' AND p.scope=j.scope
        WHERE j.updated_at>=b.since
    ), activity AS (
        SELECT date_trunc('minute',created_at) AS minute,origin,count(*) AS created,0 AS completed
        FROM recent,bounds WHERE created_at>=since GROUP BY 1,2
        UNION ALL
        SELECT date_trunc('minute',updated_at),NULL,0,count(*) FROM recent WHERE complete GROUP BY 1
    )
    SELECT statement_timestamp() AS asof, since,
        (SELECT jsonb_agg(m) FROM queue_source_minutes m WHERE m.minute>=since
             AND m.minute<=date_trunc('minute',statement_timestamp())) AS sources,
        (SELECT jsonb_agg(a) FROM activity a) AS activity,
        (SELECT jsonb_agg(t) FROM queue_job_sources t JOIN visible j USING (job_id)
            WHERE t.job_id=ANY(%(ids)s::bigint[])) AS tasks
    FROM bounds
"""


def _counts():
    return {
        "requests": 0,
        "succeeded": 0,
        "failed": 0,
        "limited": 0,
        "poolWaits": 0,
        **dict.fromkeys(_LISTING.values(), 0),
    }


def _totals():
    return {
        **_counts(),
        "lastAt": None,
        "lastSource": None,
        "lastRoute": None,
        "lastStatus": None,
        "lastOk": None,
        "sources": {name: {**_counts(), "lastAt": None} for name in PUBLIC_LABELS.values()},
    }


def _accumulate(total, row, minute=None):
    if row["source"] not in total["sources"]:
        total["sources"][row["source"]] = {**_counts(), "lastAt": None}
    source = total["sources"][row["source"]]
    succeeded = row["requests"] - row["failed"]
    if minute is not None:
        # queue_source_minutes has one row per (minute, source). Expose
        # only bar counts, not the last request or task details.
        minute["sources"][row["source"]] = {
            "requests": row["requests"], "succeeded": succeeded, "failed": row["failed"]
        }
    for counts in (total, source, minute):
        if counts is None:
            continue
        counts["requests"] += row["requests"]
        counts["succeeded"] += succeeded
        counts["failed"] += row["failed"]
        counts["limited"] += row["limited"]
        counts["poolWaits"] += row.get("pool_waits", 0)
        for column, field in _LISTING.items():
            counts[field] += row.get(column, 0)
    for stats in (total, source):
        if not stats["lastAt"] or row["last_at"] > stats["lastAt"]:
            stats.update(
                lastAt=row["last_at"],
                lastSource=row["source"],
                lastRoute=row["last_route"],
                lastStatus=row["last_status"],
                lastOk=row["last_ok"],
            )


def dashboard(db, jobs):
    """One snapshot. Trends use current task state, not a tally of successful reads."""
    # This module also records reads from sources, which reply_queue imports.
    from . import reply_queue

    by_id = {int(job["id"]): job for job in jobs}
    data = db.execute(_READ, {"minutes": WINDOW - 1, "ids": list(by_id)}).fetchone()
    trend = {}
    for n in range(WINDOW):
        at = (data["since"] + timedelta(minutes=n)).isoformat()
        trend[at] = {"at": at, **_counts(), "sources": {}, "created": 0, "completed": 0}
    totals = _totals()
    for node in peers():
        totals["sources"][node.series] = {**_counts(), "lastAt": None}
    for row in data["sources"] or []:
        _accumulate(totals, row, trend[row["minute"]])
    totals.update(
        windowMinutes=WINDOW,
        asOf=data["asof"].isoformat(),
        trend=list(trend.values()),
        created=0,
        createdBy=dict.fromkeys(("sync", "replies", "history", "other"), 0),
        replyQueueLimit=reply_queue.limit(),
        completed=0,
    )
    for row in data["activity"] or []:
        if row["minute"] in trend:
            if row["origin"]:
                totals["createdBy"][row["origin"]] += row["created"]
            for field in ("created", "completed"):
                totals[field] += row[field]
                trend[row["minute"]][field] += row[field]
    for job in jobs:
        job["requestStats"] = _totals()
    for row in data["tasks"] or []:
        _accumulate(by_id[row["job_id"]]["requestStats"], row)
    return totals

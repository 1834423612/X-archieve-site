"""Bounded public conversation work derived from verified account pages.

The ordinary status reader owns I/O, cursor isolation, ranking, rate limiting
and retry. These hints never authorize an account session or a paid lookup.
"""

import os

from psycopg import sql

from . import public_recovery
from .evidence import is_recommendation


def limit():
    try:
        return max(0, min(100, int(os.getenv("ARCHIVE_REPLY_QUEUE_LIMIT", "16"))))
    except ValueError:
        return 0


def observe(db, job, uid, items):
    """Record only rows from this public scan. Never replay the existing archive."""
    p = job["payload"]
    if not uid or job["job_type"] != "timeline" or p.get("source") != "fxembed" or not limit():
        return
    name = p["handle"].lower()
    counts = {}
    for item in items:
        raw = item.get("_evidence") or {}
        owner = raw.get("author") or {}
        count = raw.get("replies")
        if (
            type(count) is not int
            or not 0 < count < 2**63
            or item.get("_context")
            or item.get("kind") == "repost"
            or item.get("owner")
            or (item.get("author") or {}).get("id") != uid
            or owner.get("id") != uid
            or owner.get("protected") is True
            or is_recommendation(raw)
            or is_recommendation(owner)
        ):
            continue
        pid = item["id"]
        counts[pid] = max(counts.get(pid, 0), count)
    if counts:
        db.execute(
            """INSERT INTO reply_candidates(post_id,author_uid,handle,parent_job_id,reported)
               SELECT t.post_id,t.user_id,t.handle,%s,seen.n
               FROM unnest(%s::text[],%s::bigint[]) seen(id,n)
               JOIN public_reply_targets t ON t.post_id=seen.id
               WHERE t.user_id=%s AND t.handle=%s
                 AND NOT EXISTS (SELECT FROM source_progress s WHERE s.target=seen.id
                       AND s.mode='status' AND s.provider='fxembed' AND s.reply_state='visible_only')
               ON CONFLICT(post_id) DO UPDATE SET
                 reported=excluded.reported,handle=excluded.handle,parent_job_id=excluded.parent_job_id,
                 observed_at=clock_timestamp()
               WHERE reply_candidates.author_uid=excluded.author_uid
                 AND excluded.reported>reply_candidates.reported""",
            (job["job_id"], list(counts), list(counts.values()), uid, name),
        )


def dispatch(db):
    """Promote at most one hint per scheduler tick under the archive writer lock."""
    maximum = limit()
    if not maximum or public_recovery.resume_reply_scope(db, maximum):
        return
    # Walk reply_candidates_pending in order. A join followed by a sort
    # evaluated the privacy checks for the whole backlog under the writer
    # lock. The correlated scalar subquery stops after the first match.
    # Each author can have only one active lease. Prefer a new author before
    # filling the bounded buffer with jobs that must all wait for each other.
    # Keep the ordered index scan, and never check one candidate twice.
    probe = sql.SQL("""
            SELECT c.post_id FROM reply_candidates c
            WHERE c.requested<c.reported
              AND CASE WHEN (c.author_uid IN (SELECT uid FROM active WHERE uid IS NOT NULL)) = {}
                  THEN (SELECT true FROM public_reply_targets t
                   WHERE t.post_id=c.post_id AND t.user_id=c.author_uid AND t.handle=c.handle
                     AND NOT EXISTS (SELECT FROM public_target_holds WHERE retry_at>now() AND target IN
                                     ('post:'||c.post_id,'uid:'||c.author_uid,'handle:'||c.handle))
                     AND NOT EXISTS (
                         SELECT FROM jobs j LEFT JOIN source_progress p
                           ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
                         WHERE j.job_type='status' AND j.payload->>'id'=c.post_id
                           AND (j.state<>'succeeded' OR (
                               NOT j.payload ?| ARRAY['mark','replyQueue']
                               AND NOT starts_with(j.dedupe_key,'enrich:')
                               AND (p.reported_replies>=c.reported OR j.updated_at>=c.observed_at)
                           )))
                     AND NOT EXISTS (SELECT FROM source_progress s WHERE s.target=c.post_id
                           AND s.mode='status' AND s.provider='fxembed'
                           AND (s.reply_state='visible_only' OR s.direct_reply_count>=c.reported))
                   LIMIT 1) ELSE false END
            ORDER BY c.observed_at,c.post_id LIMIT 1 FOR UPDATE OF c SKIP LOCKED
    """)
    db.execute(
        sql.SQL("""WITH active AS MATERIALIZED (
            SELECT coalesce(payload->>'userId',payload->>'replyOwnerId',public_job_owner(payload)) AS uid
            FROM jobs WHERE job_type='status' AND state IN ('ready','leased')
              AND payload ?| ARRAY['replyQueue','replyRechecks']
        ), next AS (
            SELECT coalesce(({}), CASE WHEN EXISTS (SELECT FROM active) THEN ({}) END) AS post_id
            WHERE (SELECT count(*) FROM active) < %s AND {} IS NULL
        ), chosen AS (
            UPDATE reply_candidates c SET requested=reported
            FROM next WHERE c.post_id=next.post_id
            RETURNING c.*, 'replies:'||c.post_id||':'||c.reported AS scope
        )
        INSERT INTO jobs(job_type,dedupe_key,payload,parent_job_id,priority)
        SELECT 'status',scope,jsonb_build_object(
            'source','fxembed','id',post_id,'scope',scope,'replyQueue',true,
            'replyHandle',handle,'userId',author_uid,'replyExpected',reported
        ),parent_job_id,150 FROM chosen ON CONFLICT(job_type,dedupe_key) DO NOTHING""").format(
            probe.format(sql.SQL("false")), probe.format(sql.SQL("true")), public_recovery.conversation_wait()
        ),
        (maximum,),
    )


def allowed(db, payload, job_id):
    if payload.get("replyRechecks"):
        return bool(limit() and public_recovery.still_public(db, job_id))
    if not payload.get("replyQueue"):
        return True
    return bool(
        limit()
        and payload.get("source") == "fxembed"
        and db.execute(
            """SELECT 1 FROM public_reply_targets
               WHERE post_id=%s AND user_id=%s AND handle=%s""",
            (payload.get("id"), payload.get("userId"), payload.get("replyHandle")),
        ).fetchone()
    )

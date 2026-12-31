"""Bounded public conversation work derived from verified account pages.

The ordinary status reader owns I/O, cursor isolation, ranking, rate limiting
and retry. These hints never authorize an account session or a paid lookup.
"""

import os

from psycopg import sql

from . import media_queue, pool_client, public_recovery
from .evidence import is_recommendation
from .remote_state import _note_post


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


# A single extra seat is loaned only to two independent automatic public
# conversations. Identity changes, manual requests, other job kinds and equal
# roots/scopes remain exclusive. The caller serializes this test and the lease.
def _independent(alias):
    return sql.SQL("""{a}.job_type='status' AND {a}.payload->>'source'='fxembed'
        AND {a}.payload->'replyQueue'='true'::jsonb
        AND {a}.payload->>'id' IS NOT NULL AND {a}.payload->>'scope' IS NOT NULL
        AND NOT {a}.payload ?| ARRAY['mark','handle','replyRechecks','replyCheck','privateUid','loginRequired',
            'requiresLogin','publicReview','publicHandoff','sourceRefused','forceNext','anchorUserId']
        AND coalesce({a}.payload->>'checkpointOwner',{a}.payload->>'userId')={a}.payload->>'userId'""").format(
        a=sql.Identifier(alias)
    )


def _public(alias):
    # Point lookups only after a potential collision, never a hash of the archive.
    return sql.SQL("""(SELECT true FROM public_reply_targets r WHERE r.post_id={a}.payload->>'id'
        AND r.user_id={a}.payload->>'userId' AND r.handle={a}.payload->>'replyHandle' LIMIT 1)""").format(
        a=sql.Identifier(alias)
    )


def owner_fence():
    return sql.SQL(""" AND NOT EXISTS (
        SELECT FROM active busy WHERE busy.job_id<>jobs.job_id AND (
            busy.payload->>'id'=jobs.payload->>'id' OR busy.payload->>'scope'=jobs.payload->>'scope'
            OR ((coalesce(busy.payload->>'handle',busy.payload->>'replyHandle')=
                coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle')
              OR busy.uid=coalesce(jobs.payload->>'anchorUserId',jobs.payload->>'userId',
                                   jobs.payload->>'checkpointOwner',public_job_owner(jobs.payload)))
              AND CASE WHEN {candidate} AND {active}
                AND busy.uid=jobs.payload->>'userId'
                AND busy.payload->>'replyHandle'=jobs.payload->>'replyHandle'
                AND jobs.payload->>'id'<>busy.payload->>'id'
                AND jobs.payload->>'scope'<>busy.payload->>'scope'
              THEN (NOT EXISTS (SELECT FROM active other WHERE other.uid=busy.uid AND other.job_id<>busy.job_id)
                AND NOT EXISTS (SELECT FROM jobs urgent
                     WHERE urgent.state='ready' AND urgent.job_type IN ('status','timeline','window','poll_refresh')
                       AND urgent.priority<jobs.priority AND urgent.run_after<=now() AND urgent.attempts<urgent.max_attempts
                       AND (urgent.payload->>'handle'=jobs.payload->>'replyHandle'
                            OR public_job_owner(urgent.payload)=busy.uid))
                AND {candidate_public} AND {busy_public}) IS NOT TRUE
              ELSE true END)))""").format(
        candidate=_independent("jobs"), active=_independent("busy"),
        candidate_public=_public("jobs"), busy_public=_public("busy"),
    )


# Equal-priority independent owners receive their first seat before a loan.
OWNER_RANK = sql.SQL("""CASE WHEN jobs.job_type='status' AND jobs.payload ? 'replyQueue'
    AND EXISTS (SELECT FROM active busy WHERE busy.uid=jobs.payload->>'userId') THEN 1 ELSE 0 END, """)


def dispatch(db):
    """Admit one bounded wave of independent owners under the scheduler lock."""
    maximum = limit()
    if not maximum or public_recovery.resume_reply_scope(db, maximum):
        return
    batch = media_queue.pool_workers() if pool_client.enabled() else 1
    # Walk reply_candidates_pending in order. A join followed by a sort
    # evaluated the privacy checks for the whole backlog under the writer
    # lock. The correlated scalar subquery stops after the first match.
    # Each author normally owns one seat. Prefer a new author before
    # filling the bounded buffer with jobs that must all wait for each other.
    # Keep the ordered index scan, and never check one candidate twice.
    probe = sql.SQL("""
            SELECT c.post_id,c.author_uid FROM reply_candidates c
            WHERE c.requested<c.reported
              AND CASE WHEN {}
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
    return db.execute(
        sql.SQL("""WITH RECURSIVE active AS MATERIALIZED (
            SELECT coalesce(payload->>'userId',payload->>'replyOwnerId',public_job_owner(payload)) AS uid
            FROM jobs WHERE job_type='status' AND state IN ('ready','leased')
              AND payload ?| ARRAY['replyQueue','replyRechecks']
        ), wave(post_id, owners, slots) AS (
            SELECT NULL::text, ARRAY(SELECT uid FROM active WHERE uid IS NOT NULL),
                   least(%s, %s - (SELECT count(*) FROM active))
            WHERE (SELECT count(*) FROM active)<%s AND {} IS NULL
            UNION ALL
            SELECT c.post_id, array_append(w.owners,c.author_uid), w.slots-1
            FROM wave w CROSS JOIN LATERAL ({}) c WHERE w.slots>0
        ), picked AS (
            SELECT post_id FROM wave WHERE post_id IS NOT NULL
            UNION ALL
            -- If all hints belong to busy authors, queue just one behind them.
            SELECT c.post_id FROM wave w CROSS JOIN LATERAL ({}) c
            WHERE w.post_id IS NULL AND cardinality(w.owners)>0
              AND NOT EXISTS (SELECT FROM wave WHERE post_id IS NOT NULL)
        ), chosen AS (
            UPDATE reply_candidates c SET requested=reported
            FROM picked WHERE c.post_id=picked.post_id
            RETURNING c.*, 'replies:'||c.post_id||':'||c.reported AS scope
        )
        INSERT INTO jobs(job_type,dedupe_key,payload,parent_job_id,priority)
        SELECT 'status',scope,jsonb_build_object(
            'source','fxembed','id',post_id,'scope',scope,'replyQueue',true,
            'replyHandle',handle,'userId',author_uid,'replyExpected',reported
        ),parent_job_id,150 FROM chosen ON CONFLICT(job_type,dedupe_key) DO NOTHING""").format(
            public_recovery.conversation_wait(),
            probe.format(sql.SQL("NOT (c.author_uid=ANY(w.owners))")),
            probe.format(sql.SQL("c.author_uid=ANY(w.owners)")),
        ),
        (batch, maximum, maximum),
    )


def target_read(db, payload):
    """Issue this read alongside the page guard, never reuse it across HTTP."""
    if payload.get("replyQueue") and not payload.get("replyRechecks") and payload.get("source") == "fxembed":
        return db.execute(
            """SELECT 1 FROM public_reply_targets
               WHERE post_id=%s AND user_id=%s AND handle=%s""",
            (payload.get("id"), payload.get("userId"), payload.get("replyHandle")),
        )
    return None


def allowed(db, payload, job_id, *, check=None):
    if payload.get("replyRechecks"):
        return bool(limit() and public_recovery.still_public(db, job_id))
    if not payload.get("replyQueue"):
        return True
    if not limit() or payload.get("source") != "fxembed":
        return False
    return (check if check is not None else target_read(db, payload)).fetchone() is not None


def automatic(payload):
    return bool(
        payload.get("source") == "fxembed" and (payload.get("replyQueue") or payload.get("replyRechecks"))
        and not any(k in payload for k in ("mark", "privateUid", "requiresLogin", "loginRequired", "sourceRefused"))
    )


def close(db, job, release, *, reason, remote=None):
    """Finish an unreadable thread in place, preserving IDs, pages and provenance."""
    p = job["payload"]
    scope = p.get("scope", str(job["job_id"])) + ":fxembed"
    if remote:
        _note_post(db, p["id"], remote)
    db.execute(
        """INSERT INTO source_progress(scope,provider,mode,target,state,reply_state,reported_replies)
           VALUES (%s,'fxembed','status',%s,'endpoint_exhausted','visible_only',%s)
           ON CONFLICT(scope) DO UPDATE SET state='endpoint_exhausted',reply_state='visible_only',
              reported_replies=coalesce(source_progress.reported_replies,excluded.reported_replies),
              updated_at=clock_timestamp()""", (scope, p["id"], p.get("replyExpected"))
    )
    db.execute(
        """UPDATE jobs SET payload=(payload-'replyCheck') ||
             jsonb_build_object('replyClosedReason',%s::text)
             || CASE WHEN %s THEN jsonb_build_object('retiredReason','remote_post') ELSE '{}'::jsonb END
           WHERE job_id=%s""", (reason, bool(remote), job["job_id"])
    )
    release(db, job, "succeeded")


def missing(db, job, exc, release):
    """Called under the lease fence. Only count actual public content misses."""
    p = job["payload"]
    if (not automatic(p) or job.get("_poolLease") or getattr(exc, "retry_after", 0)
            or getattr(exc, "limit_recorded", False) or getattr(exc, "pool_blocked", False)):
        return False
    code = getattr(exc, "code", None)
    missing_post = getattr(exc, "status", None) in (404, 410)
    explicit = code in ("post_deleted", "post_unavailable")
    if not missing_post and not explicit and code not in ("missing_replies", "status_unavailable"):
        return False
    if not public_recovery.still_public(db, job["job_id"]):
        release(db, job, "paused", error="reply_scope_changed")
        return True
    checked = p.get("replyCheck")
    if (explicit or checked or getattr(exc, "reply_checked", False)
            or (missing_post and p.get("pool", {}).get("missing"))):
        # A missing replies array or an empty provider object says nothing
        # about the existence of the root. Never label it deleted in that case.
        remote = None
        if explicit:
            remote = code.removeprefix("post_")
        elif missing_post and (
            checked == "root" or getattr(exc, "confirmed_missing", False) or p.get("pool", {}).get("missing")
        ):
            remote = "unavailable"
        close(db, job, release, reason="remote_unavailable" if remote else "replies_unavailable", remote=remote)
        return True
    # Retry a malformed continuation on its issuer. For a missing URL check
    # the public root separately, never transferring its cursor to another API.
    check = "page" if code == "missing_replies" else "root"
    db.execute("""UPDATE jobs SET payload=payload||jsonb_build_object('replyCheck',%s::text),
                     attempts=least(attempts,max_attempts-1) WHERE job_id=%s""", (check, job["job_id"]))
    release(db, job, "ready", delay=30, error="reply_check")
    return True

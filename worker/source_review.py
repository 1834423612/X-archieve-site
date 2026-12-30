"""Check unexplained public denials and missing new accounts once per independent reader."""

from time import time

from psycopg import sql
from psycopg.types.json import Jsonb

from . import handoff, provider_limit, public_sources
from .ingest import FIRST_CAPTURE
from .media import UpstreamError

# No new leases here. The normal claim still checks source health, owner,
# pagination, and all explicit waits. A missing/disabled reader cannot strand
# the job forever. After the window the ordinary retry budget applies.
WINDOW = 300


def eligible(provider):
    return sql.SQL(""" AND CASE WHEN jobs.last_error_code='source_check'
        AND jobs.payload->'publicReview'->>'job'=jobs.job_id::text
        AND (jobs.payload->'publicReview'->>'until')::bigint>extract(epoch FROM now())
        THEN NOT (jobs.payload->'publicReview'->'tried' ? ({provider}))
             AND {subject}
        ELSE true END""").format(provider=provider, subject=handoff.PUBLIC_SUBJECT)


def current(job):
    review = job.get("payload", {}).get("publicReview")
    if (
        job.get("last_error_code") == "source_check" and isinstance(review, dict)
        and review.get("job") == job["job_id"] and review.get("until", 0) > time()
    ):
        return review
    return None


def _provider(job, exc):
    if getattr(exc, "provider", None):
        return exc.provider
    if job.get("_poolLease"):
        return provider_limit.POOL
    if (job.get("lease_owner") or "").startswith("mirror-"):
        return provider_limit.MIRROR
    return provider_limit.OFFICIAL


def _public(db, job):
    return db.execute(
        sql.SQL("""SELECT job_type='status' AND (
            payload ?| ARRAY['cursor','mirrorIssuer','replyTraversal'] OR EXISTS (
                SELECT FROM source_progress WHERE scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
                AND (cursor IS NOT NULL OR endpoint IS NOT NULL OR pages>0))) AS pinned
            FROM jobs WHERE job_id=%s AND NOT starts_with(dedupe_key,'enrich:')
            AND NOT payload ?| ARRAY['anchorPostId','privateUid','mark','loginRequired','requiresLogin']
            AND public_hold_until(payload) IS NULL AND {}""").format(handoff.PUBLIC_SUBJECT),
        (job["job_id"],),
    ).fetchone()


def resume_missing_profiles(db):
    """Give a legacy, stopped first scan one peer check under the scheduler fence."""
    if len(public_sources.providers("profile")) < 2:
        return
    db.execute(
        """WITH due AS (
            SELECT j.job_id FROM jobs j JOIN targets t ON t.handle=j.payload->>'handle'
            JOIN queue_job_sources q ON q.job_id=j.job_id AND q.source='official'
            WHERE j.job_type='timeline' AND j.priority=%s AND j.state='paused'
              AND j.payload->>'source'='fxembed' AND j.last_error_code='http_404' AND j.attempts=1
              AND t.state='paused' AND t.source='fxembed' AND t.user_id IS NULL AND t.last_success IS NULL
              AND j.lease_token=1 AND j.dedupe_key=j.payload->>'scope' AND j.payload->'anchors'='[]'::jsonb
              AND j.payload->>'userId' IS NULL AND j.payload->>'recent'='false'
              AND j.payload - ARRAY['scope','handle','recent','source','userId','anchors'] = '{}'::jsonb
              AND q.requests=4 AND q.failed=4 AND q.limited=0 AND q.saved_pages=0
              AND q.last_status=404 AND NOT q.last_ok AND q.last_route='media'
              AND q.last_at>=j.updated_at-interval '1 minute'
              AND public_hold_until(j.payload) IS NULL
              AND NOT EXISTS (SELECT FROM source_progress sp
                    WHERE sp.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed')
              AND NOT EXISTS (SELECT FROM protected_authors a WHERE a.handle=t.handle)
              AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.handle=t.handle AND a.resolved_at IS NULL)
              AND NOT EXISTS (SELECT FROM queue_job_sources peer WHERE peer.job_id=j.job_id AND peer.source<>'official')
              AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.payload->>'handle'=t.handle
                              AND n.job_id<>j.job_id)
            ORDER BY j.job_id LIMIT 8 FOR UPDATE OF j,t SKIP LOCKED
        ), resumed AS (
            UPDATE jobs j SET state='ready',last_error_code='source_check',run_after=now(),updated_at=clock_timestamp(),
                payload=j.payload||jsonb_build_object('publicReview',jsonb_build_object(
                    'job',j.job_id,'attempt',j.attempts,'until',ceil(extract(epoch FROM clock_timestamp()))::bigint+%s,
                    'tried',jsonb_build_array('fxembed'),'missing',jsonb_build_array('fxembed'),'denied',jsonb_build_array()))
            FROM due WHERE due.job_id=j.job_id RETURNING j.payload->>'handle' AS name
        ) UPDATE targets t SET state='syncing' FROM resumed r WHERE t.handle=r.name""",
        (FIRST_CAPTURE, WINDOW),
    )


def review_failure(db, job, exc, release):
    """Return true only if this failure was settled under the caller's fence."""
    p = job["payload"]
    if (
        job["job_type"] not in ("timeline", "status") or p.get("source") != provider_limit.OFFICIAL
        or getattr(exc, "retry_after", 0) or getattr(exc, "limit_recorded", False)
    ):
        return False
    denied = isinstance(exc, UpstreamError) and exc.status == 403 and getattr(exc, "generic_forbidden", False)
    missing = (
        isinstance(exc, UpstreamError) and exc.status == 404 and job.get("_missingProfile")
        and not getattr(exc, "pool_blocked", False) and job.get("priority") == FIRST_CAPTURE
        and job["job_type"] == "timeline" and not (p.get("userId") or p.get("anchorUserId"))
        and not any(k in p for k in ("profileRoute", "backlog", "reviewParked", "sourceRefused", "profileHint"))
    )
    previous = current(job)
    if not denied and not missing and not (
        previous and not getattr(exc, "pool_blocked", False)
        and (handoff.local_error(job, exc) or getattr(exc, "code", None) in ("pool_mixed", "invalid_response"))
    ):
        return False
    subject = _public(db, job)
    if not subject:
        return False
    issuer = _provider(job, exc)
    providers = set(public_sources.providers("profile" if missing else p.get("profileRoute", "replies")))
    if issuer not in providers or (missing and len(providers) < 2):
        return False

    now = int(time())
    charged = not (job["job_type"] == "timeline" and (job.get("_poolLease") or job.get("_mirrorLease")))
    expired = p.get("publicReview") or {}
    if (
        not previous and job.get("last_error_code") == "source_check"
        and expired.get("job") == job["job_id"] and expired.get("attempt", 0) >= job["max_attempts"]
    ):
        release(db, job, "dead_letter", WINDOW, "source_unconfirmed")
        return True
    review = previous or {
        "job": job["job_id"], "until": now + WINDOW, "tried": [], "denied": [],
        "attempt": job["attempts"] + int(not charged),
    }
    if issuer not in review["tried"]:
        review["tried"].append(issuer)
    if denied and issuer not in review["denied"]:
        review["denied"].append(issuer)
    if missing:
        # The failed anonymous read switched to a handle only because it
        # had no UID. Do not pin that lookup mode after a peer verifies it.
        p.pop("byHandle", None)
        if issuer not in review.setdefault("missing", []):
            review["missing"].append(issuer)
    # Do not pass a pool ticket to either anonymous reader. Retain it for
    # the pool itself and relinquish inter-page priority immediately.
    if issuer == provider_limit.POOL and p.get("pool"):
        p["pool"].pop("holdUntil", None)
        if p["pool"].get("next"):
            p["pool"]["retryAt"] = review["until"]
    # Reserve the final attempt until every compatible reader got a turn.
    check = not subject["pinned"] and not providers.issubset(review["tried"])
    count = min(review.get("attempt", job["attempts"]), job["max_attempts"])
    exhausted = count >= job["max_attempts"]
    if check and exhausted:
        count -= 1
    p.pop("publicHandoff", None)
    p["publicReview"] = review
    db.execute("UPDATE jobs SET payload=%s,attempts=%s WHERE job_id=%s", (Jsonb(p), count, job["job_id"]))
    if subject["pinned"]:
        # Conversation continuations belong to their signing host.
        release(db, job, "dead_letter" if exhausted else "ready", WINDOW, "issuer_retry")
    elif len(providers) > 1 and providers.issubset(review.get("missing", [])):
        release(db, job, "paused", error="sources_missing")
    elif len(providers) > 1 and providers.issubset(review["denied"]):
        release(db, job, "paused", error="sources_forbidden")
    elif check:
        release(db, job, "ready", error="source_check")
    else:
        release(db, job, "dead_letter" if exhausted else "ready", WINDOW, "source_unconfirmed")
    return True

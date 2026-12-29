"""Check an unexplained public 403 once per independent source on the same job."""

from time import time

from psycopg import sql
from psycopg.types.json import Jsonb

from . import handoff, pool_client, provider_limit, sources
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


def review_failure(db, job, exc, release):
    """Return true only if this failure was settled under the caller's fence."""
    p = job["payload"]
    if (
        job["job_type"] not in ("timeline", "status") or p.get("source") != provider_limit.OFFICIAL
        or getattr(exc, "retry_after", 0) or getattr(exc, "limit_recorded", False)
    ):
        return False
    denied = isinstance(exc, UpstreamError) and exc.status == 403 and getattr(exc, "generic_forbidden", False)
    previous = current(job)
    if not denied and not (
        previous and not getattr(exc, "pool_blocked", False)
        and (handoff.local_error(job, exc) or getattr(exc, "code", None) in ("pool_mixed", "invalid_response"))
    ):
        return False
    subject = _public(db, job)
    if not subject:
        return False
    issuer = _provider(job, exc)
    providers = {provider_limit.OFFICIAL}
    if sources.secondary_origin():
        providers.add(provider_limit.MIRROR)
    if pool_client.enabled() and pool_client.listing_allowed(p.get("profileRoute", "replies")):
        providers.add(provider_limit.POOL)
    if issuer not in providers:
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
    elif len(providers) > 1 and providers.issubset(review["denied"]):
        release(db, job, "paused", error="sources_forbidden")
    elif check:
        release(db, job, "ready", error="source_check")
    else:
        release(db, job, "dead_letter" if exhausted else "ready", WINDOW, "source_unconfirmed")
    return True

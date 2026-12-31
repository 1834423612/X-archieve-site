"""One early public lease for a local transport failure, never a server wait."""

import urllib3
from psycopg import sql
from psycopg.types.json import Jsonb

from . import provider_limit, route_health, source_manager, source_registry
from .media import UpstreamError

_NETWORK = {
    "TimeoutError",
    "ReadTimeoutError",
    "ConnectTimeoutError",
    "ConnectionError",
    "ConnectionResetError",
    "NewConnectionError",
    "NameResolutionError",
    "ProtocolError",
    "URLError",
}


def local_error(job, exc):
    if isinstance(exc, UpstreamError) and (
        exc.status == 408 or 500 <= exc.status < 600
    ):
        return f"http_{exc.status}"
    if getattr(exc, "code", None) == "route_cooling" and getattr(exc, "retryable", False):
        return "route_cooling"
    if isinstance(exc, route_health.Cooling):
        # The queue keeps the previous diagnostic on a skipped route probe.
        return job.get("last_error_code") or "route_cooling"
    if (
        isinstance(exc, (OSError, urllib3.exceptions.HTTPError))
        and type(exc).__name__ in _NETWORK
    ):
        return type(exc).__name__
    return None


def carry_unused(j, exc):
    """A failed pool turn or an unsent probe did not spend the anonymous turn."""
    permit = j["payload"].get("publicHandoff")
    if (
        isinstance(permit, dict)
        and permit.get("job") == j["job_id"]
        and permit.get("lease") == j["lease_token"] - 1
        and permit.get("error") == j["last_error_code"]
        and source_registry.anonymous(permit.get("failed"))
        and j["run_after"] > j["updated_at"]
        and not getattr(exc, "retry_after", 0)
        and not getattr(exc, "pool_blocked", False)
        and (isinstance(exc, provider_limit.Waiting) or local_error(j, exc)
             or getattr(exc, "code", None) == "pool_mixed")
    ):
        permit["lease"] = j["lease_token"]
        return True
    return False


def record(db, j, exc):
    """Call under the failure fence, before the job is released or a wait is unwrapped."""
    payload = j["payload"]
    if (
        j["job_type"] not in ("timeline", "status")
        or payload.get("source") != provider_limit.OFFICIAL
        or j.get("_poolLease")
        or (j.get("lease_owner") or "").startswith("pool-")
    ):
        return
    error = local_error(j, exc)
    if (
        not error
        or getattr(exc, "retry_after", 0)
        or getattr(exc, "limit_recorded", False)
    ):
        return
    failed = source_manager.provider_for(j, exc)
    if not source_registry.anonymous(failed):
        return
    previous = payload.get("publicHandoff")
    if (
        isinstance(previous, dict)
        and previous.get("job") == j["job_id"]
        and previous.get("lease") == j["lease_token"] - 1
        and j["run_after"] > j["updated_at"]
        and not getattr(exc, "pool_blocked", False)
    ):
        # This lease was borrowed before the normal retry time. Its new
        # fencing token already invalidated the permit. Do not bounce it back.
        return
    permit = {
        "job": j["job_id"],
        "lease": j["lease_token"],
        "error": error,
        "failed": None if getattr(exc, "pool_blocked", False) else failed,
    }
    if db.execute(
        """UPDATE jobs SET payload=payload||%s
           WHERE job_id=%s AND state='leased' AND lease_token=%s AND lease_owner=%s
             AND lease_until>clock_timestamp()""",
        (
            Jsonb({"publicHandoff": permit}),
            j["job_id"],
            j["lease_token"],
            j["lease_owner"],
        ),
    ).rowcount:
        payload["publicHandoff"] = permit


# These checks apply only to the early turn. Continue to use the normal queue
# rules for due work, provider-wide gates, same-owner exclusion and attempts.
_EARLY = sql.SQL("""jobs.state='ready' AND jobs.run_after>now()
    AND jobs.payload ? 'publicHandoff'
    AND jobs.job_type IN ('status','timeline') AND jobs.payload->>'source'='fxembed'
    AND jobs.payload->'publicHandoff'->>'job'=jobs.job_id::text
    AND jobs.payload->'publicHandoff'->>'lease'=jobs.lease_token::text
    AND jobs.payload->'publicHandoff'->>'failed'={failed}
    AND jobs.payload->'publicHandoff'->>'error'=jobs.last_error_code
    AND (jobs.last_error_code ~ '^http_5[0-9][0-9]$'
         OR jobs.last_error_code IN ('route_cooling','http_408','ReadTimeoutError',
             'TimeoutError','ConnectTimeoutError','ConnectionResetError','ConnectionError',
             'NewConnectionError','NameResolutionError','ProtocolError','URLError'))
    AND public_hold_until(jobs.payload) IS NULL
    AND NOT starts_with(jobs.dedupe_key,'enrich:')
    AND NOT jobs.payload ?| ARRAY['anchorPostId','privateUid','mark','loginRequired','requiresLogin',
                                  'cursor','mirrorIssuer','replyTraversal','supplementPage']
    AND jobs.payload->>'mirrorCursor' IS DISTINCT FROM 'true'
    AND NOT EXISTS (SELECT FROM source_progress sp
        WHERE sp.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
          AND (sp.cursor IS NOT NULL OR (jobs.job_type='status' AND (sp.endpoint IS NOT NULL OR sp.pages>0))))
    AND {subject}""")

PUBLIC_SUBJECT = sql.SQL("""EXISTS (
        SELECT FROM (SELECT public_job_owner(jobs.payload) AS uid,
            coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle') AS handle) subject
        WHERE NOT EXISTS (SELECT FROM protected_authors a
                          WHERE a.user_id=subject.uid OR a.handle=subject.handle)
          AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                          AND (a.user_id=subject.uid OR a.handle=subject.handle))
          AND NOT EXISTS (SELECT FROM targets t WHERE t.state='disabled'
                          AND (t.user_id=subject.uid OR t.handle=subject.handle))
          AND ((jobs.job_type='timeline' AND EXISTS (
                SELECT FROM targets t WHERE t.handle=subject.handle AND t.source='fxembed'
                  AND t.state IN ('syncing','waiting','ready')
                  AND (jobs.payload->>'anchorUserId' IS NULL OR t.user_id=jobs.payload->>'anchorUserId')
                  AND t.user_id IS NOT DISTINCT FROM subject.uid
                  AND (jobs.payload->>'userId' IS NULL OR t.user_id=jobs.payload->>'userId')
                  AND (jobs.payload->>'checkpointOwner' IS NULL OR t.user_id=jobs.payload->>'checkpointOwner')))
            OR (jobs.job_type='status' AND jobs.payload->>'id' ~ '^[1-9][0-9]*$'
                AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=jobs.payload->>'id')
                AND NOT public_post_locked(jobs.payload->>'id',subject.uid)
                AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=jobs.payload->>'id'
                                AND r.resolved_at IS NULL)
                AND NOT EXISTS (SELECT FROM posts p WHERE p.post_id=jobs.payload->>'id'
                    AND (p.availability NOT IN ('available','unknown')
                         OR (p.author_user_id IS NOT NULL AND p.author_user_id IS DISTINCT FROM subject.uid)))
                AND (NOT jobs.payload ? 'replyQueue' OR EXISTS (SELECT FROM public_reply_targets r
                     WHERE r.post_id=jobs.payload->>'id' AND r.user_id=subject.uid
                       AND r.handle=jobs.payload->>'replyHandle'))
                AND (NOT jobs.payload ? 'replyRechecks' OR EXISTS (SELECT FROM posts p
                     WHERE p.post_id=jobs.payload->>'id' AND NOT p.is_stub
                       AND p.selected_version_id IS NOT NULL AND p.author_user_id=jobs.payload->>'replyOwnerId'))))
    )""")


def eligible(lane, due, provider=None):
    """Apply after lane-specific joins; the claim itself consumes the permit atomically."""
    peers = source_registry.peers() if lane in ("source", "all", "archive", "mirror") else ()
    if peers and provider is not None:
        # One independent transport may try early. Compare with the reader
        # actually selected for this lease, never just the logical service.
        failed = sql.SQL("""ANY({}::text[])
             AND jobs.payload->'publicHandoff'->>'failed' <> ({})""").format(
            sql.Literal([provider_limit.OFFICIAL, provider_limit.MIRROR, *(n.provider for n in peers)]), provider,
        )
    else:
        failed = sql.Literal(provider_limit.OFFICIAL if lane == "mirror" else provider_limit.MIRROR)
    if lane == "mirror":
        # A primary continuation may coexist with a guest head or a separate
        # guest cursor. Use the original eligibility for either traversal.
        return sql.SQL("""(CASE WHEN jobs.run_after>now() AND jobs.payload ? 'publicHandoff'
            AND NOT (jobs.job_type='timeline' AND jobs.payload->'publicHandoff'->>'failed' IS NOT NULL
                     AND (cp.cursor IS NOT NULL OR coalesce(avail.paging,false)))
            THEN ({early} AND (jobs.job_type='status'
                OR (mt.user_id IS NULL AND NOT jobs.payload ? 'mirror')
                OR (mt.user_id IS NOT NULL AND (mp.retry_at IS NULL OR mp.retry_at<=now())
                    AND NOT EXISTS (SELECT FROM timeline_health h WHERE h.source='mirror'
                        AND h.route=list.variant AND NOT h.pagination AND h.retry_at>now()))))
            ELSE ({due}) END)""").format(
            early=_EARLY.format(failed=failed, subject=PUBLIC_SUBJECT), due=due
        )
    if lane in ("source", "all", "archive"):
        return sql.SQL("(({due}) OR ({early}))").format(
            due=due, early=_EARLY.format(failed=failed, subject=PUBLIC_SUBJECT)
        )
    return due

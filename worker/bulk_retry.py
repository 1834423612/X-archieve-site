"""User-initiated retries for public collection failures across all pending pages."""

from psycopg import sql

from . import handoff, private_targets, retry_scope
from .ingest import guard

# A failed foreground scan owns its target's paused state. Only that latest
# request may put the account back into syncing. A manual stop sets disabled.
_FOREGROUND = sql.SQL("""
    jobs.job_type='timeline' AND jobs.payload->>'backlog' IS DISTINCT FROM 'true'
    AND EXISTS (
        SELECT FROM targets t WHERE t.source='fxembed' AND t.handle=subject.handle
          AND t.state IN ('ready','waiting','syncing','paused','dead_letter')
          AND t.user_id IS NOT DISTINCT FROM subject.uid
          AND NOT EXISTS (SELECT FROM protected_authors a WHERE a.handle=t.handle OR a.user_id=t.user_id)
          AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                          AND (a.handle=t.handle OR a.user_id=t.user_id))
          AND NOT EXISTS (SELECT FROM targets d WHERE d.state='disabled' AND d.user_id=t.user_id))
    AND NOT EXISTS (
        SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id<>jobs.job_id
          AND n.payload->>'backlog' IS DISTINCT FROM 'true'
          AND (n.payload->>'handle'=subject.handle
               OR coalesce(n.payload->>'anchorUserId',n.payload->>'userId')=subject.uid)
          AND (n.state IN ('ready','leased') OR n.job_id>jobs.job_id))
""")

# Backlog checkpoints are independent of a newer incremental head. Retire
# superseded copies of the same tab and cursor, including empty first pages.
_FOLLOWUPS = sql.SQL("""
    {} AND (
        (jobs.job_type='status' AND NOT EXISTS (
            SELECT FROM jobs n WHERE n.job_type='status' AND n.payload->>'id'=jobs.payload->>'id'
              AND n.job_id<>jobs.job_id AND (n.state IN ('ready','leased') OR n.job_id>jobs.job_id)))
        OR (jobs.job_type='timeline' AND jobs.payload->>'backlog'='true'
            AND jobs.payload->>'anchorUserId' IS NOT NULL AND NOT EXISTS (
                SELECT FROM jobs n LEFT JOIN source_progress s
                  ON s.scope=coalesce(n.payload->>'scope',n.job_id::text)||':fxembed'
                WHERE n.job_type='timeline' AND n.payload->>'source'='fxembed' AND n.job_id<>jobs.job_id
                  AND (n.state IN ('ready','leased') OR n.job_id>jobs.job_id)
                  AND coalesce(n.payload->>'anchorUserId',n.payload->>'userId')=subject.uid
                  AND coalesce(n.payload->>'recoveryRoute',n.payload->>'profileRoute','replies')
                      =coalesce(jobs.payload->>'recoveryRoute',jobs.payload->>'profileRoute','replies')
                  AND coalesce(n.payload->>'byHandle','false')=coalesce(jobs.payload->>'byHandle','false')
                  AND s.cursor IS NOT DISTINCT FROM sp.cursor)))
""").format(handoff.PUBLIC_SUBJECT)

# Only the older reader surfaced otherwise unclassified pool errors as
# http_403. The new reader keeps explicit refusals separate from failed probes.
_RETRY = sql.SQL("""
    WITH due AS (
        SELECT jobs.job_id FROM jobs
        CROSS JOIN LATERAL (SELECT public_job_owner(jobs.payload) AS uid,
            coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle') AS handle) subject
        LEFT JOIN source_progress sp ON sp.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
        WHERE jobs.state IN ('paused','dead_letter') AND jobs.job_type IN ('timeline','status')
          AND jobs.payload->>'source'='fxembed' AND NOT starts_with(jobs.dedupe_key,'enrich:')
          AND (jobs.last_error_code ~ '^http_5[0-9][0-9]$' OR jobs.last_error_code IN (
               'http_401','http_408','http_425','http_429','lease_expired','route_cooling','source_unconfirmed',
               'issuer_retry','profile_unconfirmed','source_unavailable','invalid_response','missing_replies',
               'ReadTimeoutError','TimeoutError','ConnectTimeoutError','ConnectionResetError','ConnectionError',
               'NewConnectionError','NameResolutionError','ProtocolError','URLError','retry_exhausted')
            OR (jobs.last_error_code='http_403' AND jobs.updated_at<timestamptz '2026-12-28 03:15:00+00'
                AND NOT jobs.payload ? 'publicReview')
            OR (jobs.last_error_code IS NULL AND jobs.state='dead_letter' AND jobs.attempts>=jobs.max_attempts))
          AND NOT jobs.payload ?| ARRAY['privateUid','loginRequired','requiresLogin','mark','mergedInto']
          AND NOT jobs.job_id=ANY(%s::bigint[])
          AND (subject.handle IS NULL OR NOT lower(subject.handle)=ANY(%s::text[]))
          AND (subject.uid IS NULL OR NOT subject.uid=ANY(%s::text[]))
          AND (jobs.payload->>'userId' IS NULL OR jobs.payload->>'userId'=subject.uid)
          AND (jobs.payload->>'checkpointOwner' IS NULL OR jobs.payload->>'checkpointOwner'=subject.uid)
          AND (jobs.payload->'pool'->>'uid' IS NULL OR jobs.payload->'pool'->>'uid'=subject.uid)
          AND NOT EXISTS (SELECT FROM private_fx_runs r WHERE r.job_id=jobs.job_id
                  OR (r.state IN ('queued','running','waiting','retry') AND
                      (r.target_uid=subject.uid OR (r.kind='timeline' AND r.subject=subject.handle))))
          AND NOT EXISTS (SELECT FROM private_fx_progress p WHERE p.job_id=jobs.job_id)
          AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id IN
                          (jobs.payload->>'id',jobs.payload->>'anchorPostId'))
          AND NOT EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=jobs.payload->>'anchorPostId')
          AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=jobs.payload->>'anchorPostId'
                          AND r.resolved_at IS NULL)
          AND {}
        FOR UPDATE OF jobs
    ), resumed AS (
        UPDATE jobs j SET state='ready', attempts=0, last_error_code=NULL, updated_at=clock_timestamp(),
            run_after=greatest(j.run_after,now()),
            payload=({payload}-'publicReview'-'publicHandoff') #- '{{pool,holdUntil}}'
        FROM due WHERE j.job_id=due.job_id
        RETURNING j.job_type,j.payload
    ), syncing AS (
        UPDATE targets t SET state='syncing' FROM resumed r
        WHERE r.job_type='timeline' AND r.payload->>'backlog' IS DISTINCT FROM 'true'
          AND t.handle=r.payload->>'handle' AND t.source='fxembed' AND t.state<>'disabled'
    )
    SELECT count(*) AS queued FROM resumed
""")


def retry_pending(db):
    """Reuse the single-job writer lock and leases, with two set-based passes.

    Reactivate current failed targets before checking whether their history
    and comment jobs are still in the same public scope. Issuer cursors and
    retry deadlines stay intact. A second click sees already queued jobs.
    """
    guard(db)
    private = private_targets.list_targets(db)
    hidden = (
        [int(i["id"]) for i in private],
        [i["target"].lower() for i in private if i["kind"] == "timeline"],
        [i["uid"] for i in private if i["kind"] == "timeline" and i["uid"]],
    )
    return sum(
        db.execute(_RETRY.format(stage, payload=retry_scope.retry_payload(sql.SQL("j.payload"))), hidden).fetchone()["queued"]
        for stage in (_FOREGROUND, _FOLLOWUPS)
    )

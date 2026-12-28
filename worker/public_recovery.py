"""Restore useful public checkpoints without creating another archive request."""

from psycopg import sql

from .sources import secondary_origin


def conversation_wait():
    """Earliest available source for a new public conversation without a cursor."""
    if secondary_origin():
        return sql.SQL("""(SELECT min(retry_at) FROM provider_cooldowns
            WHERE provider IN ('fxembed','fxembed_mirror') AND retry_at>now() HAVING count(*)=2)""")
    return sql.SQL("(SELECT retry_at FROM provider_cooldowns WHERE provider='fxembed' AND retry_at>now())")


# All repairs run under the scheduler's writer lock. The reply queue also
# rechecks its scope at request and commit time. A formerly public URL is
# insufficient if its owner, target or access status has since changed.
_PUBLIC_POST = sql.SQL("""
    NOT j.payload ?| ARRAY['privateUid','mark']
    AND NOT starts_with(j.dedupe_key,'enrich:')
    AND EXISTS (
        SELECT FROM posts root
        WHERE root.post_id=j.payload->>'id' AND NOT root.is_stub
          AND root.selected_version_id IS NOT NULL
          AND (NOT j.payload ? 'checkpointOwner' OR root.author_user_id=j.payload->>'checkpointOwner')
          AND NOT EXISTS (SELECT FROM targets WHERE user_id=root.author_user_id AND state='disabled')
          AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=root.post_id)
          AND NOT EXISTS (SELECT FROM private_fx_items WHERE post_id=root.post_id)
          AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=root.author_user_id)
          AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=root.post_id AND resolved_at IS NULL)
          AND NOT EXISTS (SELECT FROM remote_accounts WHERE user_id=root.author_user_id AND resolved_at IS NULL)
          AND (NOT j.payload ? 'replyQueue' OR EXISTS (
              SELECT FROM public_reply_targets r WHERE r.post_id=root.post_id
                AND r.handle=j.payload->>'replyHandle' AND r.user_id=j.payload->>'userId')))
    AND NOT EXISTS (
        SELECT FROM jobs n WHERE n.job_type='status' AND n.payload->>'id'=j.payload->>'id'
          AND (n.job_id>j.job_id OR (n.job_id<>j.job_id AND n.state IN ('ready','leased'))))
""")
_PUBLIC_TIMELINE = sql.SQL("""
    EXISTS (
        SELECT FROM targets t WHERE t.source='fxembed' AND t.handle=j.payload->>'handle'
          AND t.user_id=j.payload->>'anchorUserId' AND t.state IN ('waiting','syncing','ready')
          AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id)
          AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
              AND (user_id=t.user_id OR handle=t.handle))
          AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=j.payload->>'anchorPostId'))
""")


def resume_checkpoints(db):
    """Restore old page limits and give a stalled cursor one delayed probe."""
    db.execute(
        sql.SQL("""
        WITH due AS (
            SELECT j.job_id, CASE WHEN j.job_type='status' THEN
                        (SELECT author_user_id FROM posts WHERE post_id=j.payload->>'id')
                    ELSE j.payload->>'anchorUserId' END AS owner
            FROM jobs j
            JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
            WHERE j.state='paused' AND j.payload->>'source'='fxembed' AND j.run_after<=now()
              AND (j.last_error_code='page_budget' OR
                   (j.last_error_code IN ('repeated_page','repeated_cursor','invalid_cursor')
                    AND NOT j.payload ? 'cursorProbe'))
              AND public_hold_until(j.payload) IS NULL
              AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE retry_at>now()
                  AND provider=CASE WHEN j.job_type='status' AND j.payload->>'mirrorCursor'='true'
                      AND p.cursor IS NOT NULL THEN 'fxembed_mirror' ELSE 'fxembed' END)
              AND ((j.job_type='timeline' AND j.payload->>'backlog'='true' AND p.cursor IS NOT NULL
                    AND {}
                    AND NOT EXISTS (
                        SELECT FROM jobs n JOIN source_progress s
                          ON s.scope=coalesce(n.payload->>'scope',n.job_id::text)||':fxembed'
                        WHERE n.job_type='timeline' AND n.payload->>'anchorUserId'=j.payload->>'anchorUserId'
                          AND n.payload->>'source'='fxembed' AND n.job_id<>j.job_id
                          AND n.payload->>'profileRoute'=j.payload->>'profileRoute'
                          AND coalesce(n.payload->>'byHandle','false')=coalesce(j.payload->>'byHandle','false')
                          AND s.cursor=p.cursor AND (n.state IN ('ready','leased') OR n.job_id>j.job_id)))
                OR (j.job_type='status' AND (p.cursor IS NOT NULL OR
                       (j.last_error_code='page_budget' AND j.payload->>'ranking'='recency'))
                    AND {}))
            ORDER BY j.run_after,j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        )
        UPDATE jobs j SET state='ready',attempts=0,
            payload=j.payload || jsonb_build_object('checkpointOwner',due.owner)
                    || CASE WHEN j.last_error_code='page_budget' THEN jsonb_build_object()
                            ELSE jsonb_build_object('cursorProbe',true) END,
            run_after=greatest(j.run_after,j.updated_at+CASE WHEN j.last_error_code='page_budget'
                THEN interval '1 minute' ELSE interval '30 minutes' END),
            updated_at=clock_timestamp()
        FROM due WHERE j.job_id=due.job_id
        """).format(_PUBLIC_TIMELINE, _PUBLIC_POST)
    )


def still_public(db, job_id, *, timeline=False):
    """Verify an automatic repair again before I/O and before writing it."""
    return (
        db.execute(
            sql.SQL("SELECT FROM jobs j WHERE j.job_id=%s AND {}").format(
                _PUBLIC_TIMELINE if timeline else _PUBLIC_POST
            ),
            (job_id,),
        ).fetchone()
        is not None
    )


# Aliases j (job) and p (progress) are shared by the scheduler and dashboard.
# The dashboard applies this only after pagination. Available worker slots
# can change between polls, so the displayed date is the earliest admission.
RECHECK_AT = sql.SQL("""(j.updated_at+CASE coalesce(j.payload->>'replyRechecks','0')
    WHEN '0' THEN interval '30 minutes'
    WHEN '1' THEN interval '6 hours'
    WHEN '2' THEN interval '24 hours' END)""")
RECHECK_ELIGIBLE = sql.SQL("""
    j.job_type='status' AND j.state='succeeded' AND j.payload->>'source'='fxembed'
    AND p.state='endpoint_exhausted' AND p.cursor IS NULL
    AND p.reply_state IN ('partial','status_only')
    AND (p.reported_replies>p.direct_reply_count OR
         (p.reported_replies IS NULL AND NOT j.payload ? 'replyRechecks'))
    AND NOT EXISTS (SELECT FROM reply_candidates c WHERE c.post_id=j.payload->>'id'
         AND c.reported>c.requested AND c.reported>p.reported_replies AND c.observed_at>j.updated_at)
    AND NOT EXISTS (SELECT FROM source_progress a WHERE a.target=j.payload->>'id'
         AND a.mode='status' AND a.provider='fxembed' AND a.direct_reply_count>=p.reported_replies)
    AND {}
""").format(_PUBLIC_POST)


def recheck_conversation(db, maximum):
    """Use one spare comment slot for the latest snapshot of a proven gap.

    Keep captured reply IDs across visits, resetting only the previous pass's
    traversal. No provider promises that its advertised count is attainable.
    """
    if not maximum:
        return
    db.execute(
        sql.SQL("""
        WITH candidate AS (
            SELECT j.job_id, p.scope, coalesce((j.payload->>'replyRechecks')::int,0) AS visits,
                   root.author_user_id
              FROM jobs j
              JOIN posts root ON root.post_id=j.payload->>'id'
              JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
             WHERE {} AND {}<=now()
               AND {} IS NULL AND public_hold_until(j.payload) IS NULL
               AND NOT EXISTS (SELECT FROM jobs r WHERE r.job_type='status'
                    AND r.payload ? 'replyRechecks' AND r.state IN ('ready','leased'))
               AND (SELECT count(*) FROM jobs WHERE payload ? 'replyQueue'
                    AND state IN ('ready','leased'))<%s
             ORDER BY j.updated_at,j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        ), resumed AS (
            UPDATE jobs j SET state='ready', attempts=0, last_error_code=NULL,
                priority=150, updated_at=now(),run_after=now(),
                payload=(j.payload-'mirrorCursor'-'mirrorIssuer'-'replyTraversal')||jsonb_build_object(
                    'replyRechecks', c.visits+1, 'ranking','likes','replyOwnerId',c.author_user_id)
              FROM candidate c WHERE j.job_id=c.job_id RETURNING c.scope
        )
        UPDATE source_progress p SET seen=ARRAY[]::text[] FROM resumed WHERE p.scope=resumed.scope
        """).format(RECHECK_ELIGIBLE, RECHECK_AT, conversation_wait()),
        (maximum,),
    )

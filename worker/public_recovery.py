"""Restore useful public checkpoints without creating another archive request."""

from psycopg import sql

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


def resume_checkpoints(db):
    """Restore old page limits and give a stalled cursor one delayed probe."""
    db.execute(
        sql.SQL("""
        WITH due AS (
            SELECT j.job_id FROM jobs j
            JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
            WHERE j.state='paused' AND j.payload->>'source'='fxembed' AND j.run_after<=now()
              AND (j.last_error_code='page_budget' OR
                   (j.last_error_code IN ('repeated_page','repeated_cursor','invalid_cursor')
                    AND NOT j.payload ? 'cursorProbe'))
              AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed' AND retry_at>now())
              AND ((j.job_type='timeline' AND j.payload->>'backlog'='true' AND p.cursor IS NOT NULL
                    AND EXISTS (
                        SELECT FROM targets t WHERE t.source='fxembed' AND t.handle=j.payload->>'handle'
                          AND t.user_id=j.payload->>'anchorUserId' AND t.state IN ('waiting','syncing','ready')
                          AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id)
                          AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                              AND (user_id=t.user_id OR handle=t.handle))
                          AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=j.payload->>'anchorPostId'))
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
            payload=CASE WHEN j.last_error_code='page_budget' THEN j.payload
                         ELSE j.payload||jsonb_build_object('cursorProbe',true) END,
            run_after=greatest(j.run_after,j.updated_at+CASE WHEN j.last_error_code='page_budget'
                THEN interval '1 minute' ELSE interval '30 minutes' END),
            updated_at=clock_timestamp()
        FROM due WHERE j.job_id=due.job_id
        """).format(_PUBLIC_POST)
    )

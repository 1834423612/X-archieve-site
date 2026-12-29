"""Eligibility shared by the public queue and its manual controls."""

# A completed or active replacement for the same first page supersedes an
# exhausted copy. Never hide a saved cursor, a private job or a manual pause.
SUPERSEDED = """CASE
    WHEN j.job_type='timeline' AND j.state='paused' AND j.payload->>'reviewParked'='true'
         AND j.payload->>'backlog'='true' AND j.last_error_code IN ('profile_suspended','profile_suspected')
    THEN EXISTS (SELECT FROM jobs head WHERE head.job_type='timeline'
              AND head.payload->>'handle'=j.payload->>'handle' AND head.payload->>'reviewParked'='true'
              AND head.payload->>'backlog' IS DISTINCT FROM 'true'
              AND head.state IN ('ready','leased','paused')
              AND public_job_owner(head.payload)=public_job_owner(j.payload))
    WHEN j.job_type='timeline' AND j.state='dead_letter'
       AND j.payload->>'backlog'='true' AND j.payload->>'anchorUserId' IS NOT NULL
       AND NOT coalesce(j.payload->'pool' ? 'next',false)
       AND NOT EXISTS (SELECT FROM source_progress old WHERE
            old.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed' AND old.cursor IS NOT NULL)
    THEN EXISTS (
        SELECT FROM jobs n LEFT JOIN source_progress sp2
           ON sp2.scope=coalesce(n.payload->>'scope',n.job_id::text)||':fxembed'
         WHERE n.job_type='timeline' AND n.job_id>j.job_id
           AND (n.state IN ('ready','leased','succeeded') OR n.payload->>'reviewParked'='true')
           AND n.payload->>'handle'=j.payload->>'handle' AND n.payload->>'source'='fxembed'
           AND coalesce(n.payload->>'anchorUserId',n.payload->>'userId')=j.payload->>'anchorUserId'
           AND coalesce(n.payload->>'recoveryRoute',n.payload->>'profileRoute','replies')
               =coalesce(j.payload->>'recoveryRoute',j.payload->>'profileRoute','replies')
           AND coalesce(n.payload->>'byHandle','false')=coalesce(j.payload->>'byHandle','false')
           AND sp2.cursor IS NULL)
    ELSE false END"""

# A missing post is excluded from automatic replies. Only a manual check can
# ignore that observation, with the other scope checks still in force.
MISSING_REPLY = """jobs.job_type='status' AND jobs.payload->>'replyQueue'='true'
  AND jobs.payload->>'source'='fxembed'
  AND NOT jobs.payload ?| ARRAY['replyRechecks','checkpointOwner','privateUid','loginRequired',
                                'requiresLogin','sourceRefused','mark','publicReview']
  AND EXISTS (
      SELECT FROM posts root JOIN targets t ON t.user_id=root.author_user_id
        JOIN remote_posts r ON r.post_id=root.post_id AND r.reason='unavailable' AND r.resolved_at IS NULL
      WHERE root.post_id=jobs.payload->>'id' AND NOT root.is_stub AND root.selected_version_id IS NOT NULL
        AND root.availability IN ('available','unknown') AND t.user_id=jobs.payload->>'userId'
        AND t.handle=jobs.payload->>'replyHandle' AND t.source='fxembed'
        AND t.state IN ('syncing','waiting','ready') AND t.capture_policy->>'comments' IS DISTINCT FROM 'false'
        AND NOT public_post_locked(root.post_id,t.user_id)
        AND NOT EXISTS (SELECT FROM protected_authors pa WHERE pa.handle=t.handle)
        AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=root.post_id)
        AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                        AND (a.user_id=t.user_id OR a.handle=t.handle))
        AND NOT EXISTS (SELECT FROM targets d WHERE d.user_id=t.user_id AND d.state='disabled')
        AND NOT EXISTS (SELECT FROM jobs newer WHERE newer.job_type='status'
            AND newer.payload->>'id'=root.post_id AND newer.job_id<>jobs.job_id
            AND (newer.state IN ('ready','leased') OR newer.job_id>jobs.job_id)))"""

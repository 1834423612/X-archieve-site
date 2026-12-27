-- A hint can only be created from an observed, anonymous target timeline.
-- Keep one high-water mark per post across repeated pages and source switches.
CREATE TABLE reply_candidates (
    post_id text PRIMARY KEY REFERENCES posts(post_id) ON DELETE CASCADE,
    author_uid text NOT NULL,
    handle text NOT NULL,
    parent_job_id bigint NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    reported bigint NOT NULL CHECK (reported > 0),
    requested bigint NOT NULL DEFAULT 0 CHECK (requested BETWEEN 0 AND reported),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE INDEX reply_candidates_pending ON reply_candidates(observed_at,post_id)
    WHERE requested < reported;
CREATE INDEX reply_jobs_active ON jobs(job_id)
    WHERE payload ? 'replyQueue' AND state IN ('ready','leased');
CREATE INDEX status_jobs_by_post ON jobs((payload->>'id'),state) WHERE job_type='status';
CREATE INDEX reply_progress_by_post ON source_progress(target,direct_reply_count)
    WHERE mode='status' AND provider='fxembed';

-- A public observation does not override later evidence of a private target.
-- This predicate must still hold at dispatch, before I/O and at commit.
CREATE VIEW public_reply_targets AS
SELECT p.post_id,t.user_id,t.handle
FROM posts p JOIN targets t ON p.author_user_id=t.user_id
WHERE NOT p.is_stub AND p.selected_version_id IS NOT NULL
  AND t.source='fxembed' AND t.state IN ('syncing','waiting','ready')
  AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
  AND NOT EXISTS (SELECT FROM protected_authors a WHERE a.user_id=t.user_id)
  AND NOT EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=p.post_id)
  AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=p.post_id AND r.resolved_at IS NULL)
  AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                  AND (a.user_id=t.user_id OR a.handle=t.handle));

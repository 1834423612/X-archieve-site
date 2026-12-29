-- A target belongs to the shared queue. Linking it never changes the owner's policy.
ALTER TABLE targets ADD COLUMN capture_policy jsonb NOT NULL DEFAULT '{}'::jsonb
    CHECK (jsonb_typeof(capture_policy) = 'object');

-- Apply changes to pending and in-flight automatic comment tasks as well.
CREATE OR REPLACE VIEW public_reply_targets AS
SELECT p.post_id,t.user_id,t.handle
FROM posts p JOIN targets t ON p.author_user_id=t.user_id
WHERE NOT p.is_stub AND p.selected_version_id IS NOT NULL
  AND t.capture_policy->>'comments' IS DISTINCT FROM 'false'
  AND t.source='fxembed' AND t.state IN ('syncing','waiting','ready')
  AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
  AND NOT public_post_locked(p.post_id,t.user_id)
  AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=p.post_id AND r.resolved_at IS NULL)
  AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                  AND (a.user_id=t.user_id OR a.handle=t.handle));

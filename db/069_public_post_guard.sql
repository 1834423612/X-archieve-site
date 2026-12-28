-- An anonymous conversation must stay public through dispatch, retries, and
-- response commit. Bind protection to the stable author, not a recycled name.
-- A protected record or private import locks that post, never its neighbours.
CREATE FUNCTION public_post_locked(pid text, uid text) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT FROM protected_authors a WHERE a.user_id=uid)
        OR EXISTS (SELECT FROM remote_accounts a
                   WHERE a.user_id=uid AND a.reason='protected' AND a.resolved_at IS NULL)
        OR EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=pid)
        OR EXISTS (SELECT FROM source_records s
                   WHERE s.post_id=pid AND s.body #>> '{author,protected}'='true')
$$;

CREATE OR REPLACE VIEW public_reply_targets AS
SELECT p.post_id,t.user_id,t.handle
FROM posts p JOIN targets t ON p.author_user_id=t.user_id
WHERE NOT p.is_stub AND p.selected_version_id IS NOT NULL
  AND t.source='fxembed' AND t.state IN ('syncing','waiting','ready')
  AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
  AND NOT public_post_locked(p.post_id,t.user_id)
  AND NOT EXISTS (SELECT FROM remote_posts r WHERE r.post_id=p.post_id AND r.resolved_at IS NULL)
  AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                  AND (a.user_id=t.user_id OR a.handle=t.handle));

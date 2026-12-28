-- A private repost with its own wrapper ID belongs to the outer account.
-- Check the merged candidates so a status link or another timeline cannot
-- grant the same snapshot (including its old versions and attachments).
CREATE OR REPLACE VIEW site_reader.visible_ids AS
WITH candidates AS (
    SELECT target AS post_id FROM xarchive.site_links
    WHERE owner_id=site_reader.viewer() AND kind='status'
    UNION
    SELECT e.displayed_post_id FROM xarchive.timeline_events e
    JOIN site_reader.subjects s ON s.uid=e.owner_user_id
)
SELECT c.post_id FROM candidates c
WHERE NOT EXISTS (
    SELECT FROM xarchive.timeline_events w
    WHERE w.displayed_post_id=c.post_id AND w.event_kind='repost'
      AND w.source_event_id=w.displayed_post_id
      -- Includes private_fx_items even if the author has since gone public.
      AND xarchive.public_post_locked(w.displayed_post_id,w.owner_user_id)
      AND NOT EXISTS (
          SELECT FROM xarchive.site_users u
          WHERE u.id=site_reader.viewer() AND (
              u.role='admin' OR (u.can_view_protected AND EXISTS (
                  SELECT FROM xarchive.site_links l
                  WHERE l.owner_id=u.id AND l.kind='handle' AND l.x_uid=w.owner_user_id
              ))
          )
      )
);

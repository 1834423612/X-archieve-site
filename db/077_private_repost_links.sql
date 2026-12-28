-- A bookmark for the original is insufficient if the only available
-- copy is a private repost. Gate the ID before posts, profile and media
-- views. Independent publication and other linked timelines remain valid.
CREATE OR REPLACE VIEW site_reader.visible_ids AS
WITH candidates AS (
    SELECT l.target AS post_id FROM xarchive.site_links l
    WHERE l.owner_id=site_reader.viewer() AND l.kind='status'
      AND (
          NOT EXISTS (
              SELECT FROM xarchive.timeline_events e
              JOIN xarchive.private_fx_reposts r USING(event_id)
              WHERE e.displayed_post_id=l.target
          ) OR EXISTS (
              SELECT FROM xarchive.timeline_events e
              WHERE e.displayed_post_id=l.target AND e.event_kind<>'repost'
          )
      )
    UNION
    SELECT displayed_post_id FROM site_reader.linked_events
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

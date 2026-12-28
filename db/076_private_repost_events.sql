-- Protect the act of reposting, not an independently readable original.
CREATE TABLE private_fx_reposts (
    job_id bigint NOT NULL REFERENCES private_fx_progress(job_id) ON DELETE CASCADE,
    event_id bigint NOT NULL REFERENCES timeline_events(event_id) ON DELETE CASCADE,
    PRIMARY KEY (job_id,event_id)
);
CREATE INDEX private_fx_reposts_event ON private_fx_reposts(event_id);

-- A saved link to a post or a different account sharing that post cannot
-- establish permission to see this owner's repost, even after unlocking.
CREATE VIEW site_reader.linked_events AS
SELECT e.* FROM xarchive.timeline_events e
JOIN site_reader.subjects s ON s.uid=e.owner_user_id
WHERE NOT EXISTS (SELECT FROM xarchive.private_fx_reposts r WHERE r.event_id=e.event_id)
   OR EXISTS (SELECT FROM xarchive.site_users u WHERE u.id=site_reader.viewer()
              AND (u.role='admin' OR u.can_view_protected));

-- Existing private wrappers still require access after merging all routes.
CREATE OR REPLACE VIEW site_reader.visible_ids AS
WITH candidates AS (
    SELECT target AS post_id FROM xarchive.site_links
    WHERE owner_id=site_reader.viewer() AND kind='status'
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

CREATE OR REPLACE VIEW site_reader.timeline_events AS
SELECT e.* FROM xarchive.timeline_events e
WHERE (e.event_id IN (SELECT event_id FROM site_reader.linked_events)
   OR (e.event_kind<>'repost' AND e.displayed_post_id IN (
       SELECT target FROM xarchive.site_links WHERE kind='status' AND owner_id=site_reader.viewer())))
  AND EXISTS (SELECT FROM site_reader.posts p WHERE p.post_id=e.displayed_post_id);

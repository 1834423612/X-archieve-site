-- Apply the same protected-content gate as site_reader.restricted in sets.
-- The old scalar function performed up to four lookups per candidate post.
CREATE OR REPLACE VIEW site_reader.posts AS
SELECT p.* FROM xarchive.posts p JOIN site_reader.visible_ids ids USING(post_id)
WHERE NOT p.is_stub AND p.selected_version_id IS NOT NULL
  AND NOT EXISTS (SELECT FROM site_reader.marks m WHERE m.post_id=p.post_id AND m.hidden)
  AND NOT EXISTS (SELECT FROM xarchive.exclusions x WHERE x.post_id=p.post_id)
  AND (
    EXISTS (SELECT FROM xarchive.site_users WHERE id=site_reader.viewer()
            AND (role='admin' OR can_view_protected))
    OR (NOT EXISTS (SELECT FROM xarchive.protected_authors pa WHERE pa.user_id=p.author_user_id)
        AND NOT EXISTS (SELECT FROM xarchive.private_fx_items i WHERE i.post_id=p.post_id)
        AND NOT EXISTS (SELECT FROM xarchive.source_records sr
                        WHERE sr.post_id=p.post_id AND sr.body #>> '{author,protected}'='true'))
  );

-- Keep event ownership independent of post visibility. Every reader of this
-- intermediate relation must also check the post grant, as below.
CREATE VIEW site_reader.event_candidates AS
SELECT e.* FROM xarchive.timeline_events e
WHERE e.event_id IN (SELECT event_id FROM site_reader.linked_events)
   OR (e.event_kind<>'repost' AND e.displayed_post_id IN (
       SELECT target FROM xarchive.site_links WHERE kind='status' AND owner_id=site_reader.viewer()));

CREATE OR REPLACE VIEW site_reader.timeline_events AS
SELECT e.* FROM site_reader.event_candidates e
JOIN site_reader.posts p ON p.post_id=e.displayed_post_id;

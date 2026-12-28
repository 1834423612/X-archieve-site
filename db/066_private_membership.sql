-- A URL is not authorization to use private material already in the pool.
CREATE FUNCTION site_reader.restricted(viewer_id bigint, uid text, pid text) RETURNS boolean
LANGUAGE sql STABLE AS $$
    SELECT NOT EXISTS (SELECT FROM xarchive.site_users
                       WHERE id=viewer_id AND (role='admin' OR can_view_protected))
       AND (EXISTS(SELECT FROM xarchive.protected_authors pa WHERE pa.user_id=uid)
            OR (pid IS NOT NULL AND (
                EXISTS (SELECT FROM xarchive.private_fx_items i WHERE i.post_id=pid)
                OR EXISTS (SELECT FROM xarchive.source_records sr
                           WHERE sr.post_id=pid AND sr.body #>> '{author,protected}'='true'))))
$$;

CREATE OR REPLACE VIEW site_reader.subjects AS
    SELECT DISTINCT x_uid AS uid FROM xarchive.site_links
    WHERE owner_id=site_reader.viewer() AND kind='handle' AND x_uid IS NOT NULL
      AND NOT site_reader.restricted(owner_id,x_uid,NULL);

CREATE OR REPLACE VIEW site_reader.posts AS
    SELECT p.* FROM xarchive.posts p JOIN site_reader.visible_ids ids USING(post_id)
    WHERE NOT p.is_stub AND p.selected_version_id IS NOT NULL
      AND NOT EXISTS (SELECT FROM site_reader.marks m WHERE m.post_id=p.post_id AND m.hidden)
      AND NOT EXISTS (SELECT FROM xarchive.exclusions x WHERE x.post_id=p.post_id)
      AND NOT site_reader.restricted(site_reader.viewer(),p.author_user_id,p.post_id);

CREATE OR REPLACE VIEW site_reader.timeline_events AS
    SELECT e.* FROM xarchive.timeline_events e
    WHERE (e.owner_user_id IN (SELECT uid FROM site_reader.subjects)
       OR (e.event_kind<>'repost' AND e.displayed_post_id IN (
           SELECT target FROM xarchive.site_links WHERE kind='status' AND owner_id=site_reader.viewer())))
      AND EXISTS (SELECT FROM site_reader.posts p WHERE p.post_id=e.displayed_post_id);

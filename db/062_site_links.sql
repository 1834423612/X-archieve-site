-- Shared X snapshots remain immutable from the perspective of a member.
-- The account link follows a stable X id, never subsequent handle changes.
CREATE TABLE site_links (
    owner_id bigint NOT NULL REFERENCES site_users ON DELETE CASCADE,
    kind text NOT NULL CHECK (kind IN ('handle','status')),
    target text NOT NULL,
    x_uid text,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (owner_id, kind, target)
);
CREATE INDEX site_links_pending ON site_links(target) WHERE kind='handle' AND x_uid IS NULL;
CREATE INDEX site_links_accounts ON site_links(owner_id,x_uid) WHERE kind='handle';

CREATE FUNCTION site_resolve_target() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE xarchive.site_links SET x_uid=NEW.user_id
    WHERE kind='handle' AND target=NEW.handle AND x_uid IS NULL;
    RETURN NEW;
END
$$;
CREATE TRIGGER site_resolve_target AFTER INSERT OR UPDATE OF user_id ON targets
    FOR EACH ROW WHEN (NEW.user_id IS NOT NULL) EXECUTE FUNCTION site_resolve_target();

CREATE TABLE site_marks (
    owner_id bigint NOT NULL REFERENCES site_users ON DELETE CASCADE,
    post_id text NOT NULL,
    liked boolean NOT NULL DEFAULT false,
    bookmarked boolean NOT NULL DEFAULT false,
    hidden boolean NOT NULL DEFAULT false,
    PRIMARY KEY (owner_id,post_id)
);
CREATE TABLE site_hidden_media (
    owner_id bigint NOT NULL REFERENCES site_users ON DELETE CASCADE,
    variant_id bigint NOT NULL,
    PRIMARY KEY (owner_id,variant_id)
);

-- Only reader queries run with this schema first, inside one transaction.
-- Without a viewer set every scoped view is empty.
CREATE SCHEMA site_reader;
REVOKE CREATE ON SCHEMA site_reader FROM PUBLIC;
CREATE FUNCTION site_reader.viewer() RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT nullif(current_setting('xarchive.viewer', true),'')::bigint
$$;
CREATE VIEW site_reader.subjects AS
    SELECT DISTINCT x_uid AS uid FROM xarchive.site_links
    WHERE owner_id=site_reader.viewer() AND kind='handle' AND x_uid IS NOT NULL;
CREATE VIEW site_reader.marks AS
    SELECT post_id,liked,bookmarked,hidden FROM xarchive.site_marks
    WHERE owner_id=site_reader.viewer();
CREATE VIEW site_reader.visible_ids AS
    SELECT target AS post_id FROM xarchive.site_links
    WHERE owner_id=site_reader.viewer() AND kind='status'
    UNION
    SELECT e.displayed_post_id FROM xarchive.timeline_events e
    JOIN site_reader.subjects s ON s.uid=e.owner_user_id;
CREATE VIEW site_reader.posts AS
    SELECT p.* FROM xarchive.posts p JOIN site_reader.visible_ids ids USING(post_id)
    WHERE NOT p.is_stub AND p.selected_version_id IS NOT NULL
      AND NOT EXISTS (SELECT FROM site_reader.marks m WHERE m.post_id=p.post_id AND m.hidden)
      AND NOT EXISTS (SELECT FROM xarchive.exclusions x WHERE x.post_id=p.post_id);
CREATE VIEW site_reader.timeline_events AS
    SELECT e.* FROM xarchive.timeline_events e
    WHERE (e.owner_user_id IN (SELECT uid FROM site_reader.subjects)
       OR (e.event_kind<>'repost' AND e.displayed_post_id IN (
           SELECT target FROM xarchive.site_links WHERE kind='status' AND owner_id=site_reader.viewer())))
      AND NOT EXISTS (SELECT FROM site_reader.marks m WHERE m.post_id=e.displayed_post_id AND m.hidden);
CREATE VIEW site_reader.post_relations AS
    SELECT r.* FROM xarchive.post_relations r
    WHERE EXISTS(SELECT FROM site_reader.posts p WHERE p.post_id=r.target_post_id)
      AND EXISTS(SELECT FROM site_reader.posts p WHERE p.post_id=r.source_post_id);
CREATE VIEW site_reader.current_authors AS
    SELECT a.* FROM xarchive.current_authors a WHERE a.id IN (
        SELECT uid FROM site_reader.subjects
        UNION SELECT author_user_id FROM site_reader.posts);
CREATE VIEW site_reader.media_variants AS
    SELECT v.* FROM xarchive.media_variants v
    WHERE NOT EXISTS (SELECT FROM xarchive.site_hidden_media h
                      WHERE h.owner_id=site_reader.viewer() AND h.variant_id=v.variant_id)
      AND (EXISTS (SELECT FROM xarchive.media_slots s
                   JOIN xarchive.post_versions pv ON pv.version_id=s.post_version_id
                   JOIN site_reader.posts p ON p.post_id=pv.post_id
                   WHERE s.slot_id=v.slot_id)
        OR EXISTS (SELECT FROM xarchive.profile_assets a
                   JOIN site_reader.current_authors u ON a.user_id=u.id
                   WHERE a.slot_id=v.slot_id));

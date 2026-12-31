-- Legacy archives belong to the administrative scope. A deleted account's
-- exports must never become shared by losing a nullable foreign key.
ALTER TABLE site_users ADD COLUMN can_export boolean NOT NULL DEFAULT false;
ALTER TABLE reading_exports ADD COLUMN owner_id bigint CHECK (owner_id > 0);
CREATE INDEX reading_exports_by_owner ON reading_exports(owner_id,created_at DESC,export_id DESC);

-- Invalidate even a build in flight. A later permission grant cannot revive
-- a previous private copy. New packages always use the scoped reader.
CREATE FUNCTION revoke_member_exports() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE xarchive.reading_exports SET revoked_at=clock_timestamp()
      WHERE owner_id=OLD.id AND revoked_at IS NULL AND cleaned_at IS NULL;
    RETURN NULL;
END;
$$;
CREATE TRIGGER reading_exports_grant AFTER UPDATE OF role,can_export,can_view_protected ON site_users
    FOR EACH ROW WHEN (OLD.role IS DISTINCT FROM NEW.role OR (OLD.can_export AND NOT NEW.can_export)
                      OR (OLD.can_view_protected AND NOT NEW.can_view_protected))
    EXECUTE FUNCTION revoke_member_exports();
CREATE TRIGGER reading_exports_user AFTER DELETE ON site_users
    FOR EACH ROW EXECUTE FUNCTION revoke_member_exports();

-- A member can hide posts or individual attachments independently of global
-- exclusions. Revoke only that member's copies, including a build whose post
-- membership is still uncommitted. Hiding a post never touches another user.
CREATE FUNCTION revoke_hidden_exports() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    pid text;
BEGIN
    IF TG_TABLE_NAME='site_hidden_media' THEN
        SELECT pv.post_id INTO pid FROM xarchive.media_variants v
          JOIN xarchive.media_slots ms USING(slot_id)
          JOIN xarchive.post_versions pv ON pv.version_id=ms.post_version_id
          WHERE v.variant_id=NEW.variant_id;
    ELSE
        pid := NEW.post_id;
    END IF;
    UPDATE xarchive.reading_exports e SET revoked_at=clock_timestamp()
      WHERE e.owner_id=NEW.owner_id AND e.revoked_at IS NULL AND e.cleaned_at IS NULL AND (
            EXISTS(SELECT FROM xarchive.reading_export_posts rp
                   WHERE rp.post_id=pid AND rp.export_id=e.export_id)
         OR (e.expires_at IS NULL AND EXISTS(SELECT FROM xarchive.timeline_events t
                WHERE t.owner_user_id=e.account_id AND t.displayed_post_id=pid)));
    RETURN NULL;
END;
$$;
CREATE TRIGGER reading_exports_hidden_media AFTER INSERT ON site_hidden_media
    FOR EACH ROW EXECUTE FUNCTION revoke_hidden_exports();
CREATE TRIGGER reading_exports_hidden_post AFTER INSERT OR UPDATE OF hidden ON site_marks
    FOR EACH ROW WHEN (NEW.hidden)
    EXECUTE FUNCTION revoke_hidden_exports();

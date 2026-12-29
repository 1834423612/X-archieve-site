-- A batch is reusable only while every row still points to its receipt.
-- Reimporting one changed entry invalidates the old batch without a log.
ALTER TABLE site_import_entries
    ADD COLUMN batch_hash bytea,
    ADD COLUMN batch_count smallint;
CREATE INDEX site_import_receipts ON site_import_entries(owner_id,uid,batch_hash)
    WHERE batch_hash IS NOT NULL;

ALTER TABLE site_import_media
    ADD COLUMN upload_hash text,
    ADD COLUMN pending_hash text,
    ADD COLUMN received jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN pending_at timestamptz;
CREATE INDEX site_import_stale ON site_import_media(pending_at) WHERE pending_at IS NOT NULL;

-- Reserve space once per file. Never scan a member's entire media library
-- for each new slot in an archive with thousands of attachments.
ALTER TABLE site_import_accounts
    ADD COLUMN media_bytes bigint NOT NULL DEFAULT 0,
    ADD COLUMN media_slots integer NOT NULL DEFAULT 0;
UPDATE site_import_accounts a SET media_bytes=m.used,media_slots=m.slots
FROM (SELECT owner_id,uid,sum(size_bytes+pending_total) AS used,count(*) AS slots
      FROM site_import_media GROUP BY owner_id,uid) m
WHERE (a.owner_id,a.uid)=(m.owner_id,m.uid);

CREATE FUNCTION track_import_usage() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    delta bigint := coalesce(NEW.size_bytes+NEW.pending_total,0)-coalesce(OLD.size_bytes+OLD.pending_total,0);
    slots integer := CASE TG_OP WHEN 'INSERT' THEN 1 WHEN 'DELETE' THEN -1 ELSE 0 END;
BEGIN
    IF delta<>0 OR slots<>0 THEN
        UPDATE xarchive.site_import_accounts
        SET media_bytes=media_bytes+delta,media_slots=media_slots+slots
        WHERE owner_id=coalesce(NEW.owner_id,OLD.owner_id) AND uid=coalesce(NEW.uid,OLD.uid);
    END IF;
    RETURN NULL;
END
$$;
CREATE TRIGGER track_import_usage AFTER INSERT OR UPDATE OF size_bytes,pending_total OR DELETE
ON site_import_media FOR EACH ROW EXECUTE FUNCTION track_import_usage();

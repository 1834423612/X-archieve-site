ALTER TABLE site_import_accounts
    ADD COLUMN import_updated_at timestamptz,
    ADD COLUMN import_completed boolean NOT NULL DEFAULT false;
ALTER TABLE site_import_media ADD COLUMN zip_crc32 text;

CREATE FUNCTION touch_personal_import() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.import_updated_at := clock_timestamp();
    NEW.import_completed := false;
    RETURN NEW;
END
$$;
CREATE TRIGGER touch_personal_import BEFORE UPDATE OF media_bytes,media_slots ON site_import_accounts
FOR EACH ROW EXECUTE FUNCTION touch_personal_import();

-- Keep quota reservation and slot locking in a single round trip to Postgres.
-- A continuation needs only its slot, never the account-wide quota lock.
CREATE FUNCTION lock_import_slot(member_id bigint, account_uid text, pid text, position_no smallint,
                                 fingerprint text, total_bytes bigint, byte_limit bigint)
RETURNS jsonb LANGUAGE plpgsql SET search_path=xarchive,pg_catalog AS $$
DECLARE
    existing site_import_media%ROWTYPE;
    capacity bigint;
    slots bigint;
BEGIN
    SELECT * INTO existing FROM site_import_media
        WHERE (owner_id,uid,post_id,slot)=(member_id,account_uid,pid,position_no)
          AND pending_hash=fingerprint AND pending_total=total_bytes FOR UPDATE;
    IF FOUND THEN
        RETURN to_jsonb(existing);
    END IF;
    PERFORM 1 FROM site_users WHERE id=member_id FOR NO KEY UPDATE;
    IF NOT EXISTS (SELECT FROM site_import_entries
        WHERE (owner_id,uid,kind,post_id)=(member_id,account_uid,'post',pid)) THEN
        RETURN jsonb_build_object('error',404);
    END IF;
    SELECT * INTO existing FROM site_import_media
        WHERE (owner_id,uid,post_id,slot)=(member_id,account_uid,pid,position_no) FOR UPDATE;
    SELECT byte_limit-coalesce(sum(media_bytes),0),coalesce(sum(media_slots),0) INTO capacity,slots
        FROM site_import_accounts WHERE owner_id=member_id;
    IF existing.owner_id IS NULL THEN
        IF slots>=100000 OR capacity<total_bytes THEN
            RETURN jsonb_build_object('error',413);
        END IF;
        INSERT INTO site_import_media(owner_id,uid,post_id,slot)
            VALUES(member_id,account_uid,pid,position_no) RETURNING * INTO existing;
    END IF;
    RETURN to_jsonb(existing)||jsonb_build_object('capacity',capacity+existing.pending_total);
END
$$;

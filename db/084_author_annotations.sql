-- Notes belong to website readers and never change the shared X profile.
CREATE TABLE site_author_aliases (
    owner_id bigint NOT NULL REFERENCES site_users(id) ON DELETE CASCADE,
    user_id text NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    alias text NOT NULL CHECK (length(alias) BETWEEN 1 AND 50),
    PRIMARY KEY (owner_id, user_id)
);

-- Consecutive responses are already immutable user_snapshots. A single
-- response may mention an author more than once, with different fields.
-- Preserve only those intra-response edits before the existing UPSERT.
CREATE TABLE user_snapshot_edits (
    revision bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    snapshot_id bigint NOT NULL REFERENCES user_snapshots(snapshot_id) ON DELETE CASCADE,
    display_name text,
    biography text,
    private_profile boolean NOT NULL
);
CREATE INDEX user_snapshot_edits_snapshot_idx ON user_snapshot_edits(snapshot_id);

CREATE FUNCTION preserve_profile_edit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    INSERT INTO xarchive.user_snapshot_edits(snapshot_id,display_name,biography,private_profile)
    VALUES (OLD.snapshot_id, OLD.display_name, OLD.biography, OLD.private_profile);
    RETURN NEW;
END
$$;

CREATE TRIGGER preserve_profile_edit BEFORE UPDATE OF display_name, biography ON user_snapshots
FOR EACH ROW WHEN (
    (OLD.display_name IS NOT NULL OR OLD.biography IS NOT NULL)
    AND (OLD.display_name IS DISTINCT FROM NEW.display_name OR OLD.biography IS DISTINCT FROM NEW.biography)
) EXECUTE FUNCTION preserve_profile_edit();

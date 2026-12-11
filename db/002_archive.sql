CREATE TABLE exclusions (
  post_id text PRIMARY KEY CHECK (post_id ~ '^[0-9]+$'),
  excluded_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE marks (
  post_id text PRIMARY KEY REFERENCES posts, liked boolean NOT NULL DEFAULT false,
  bookmarked boolean NOT NULL DEFAULT false
);
-- Record-level snapshots make deletion local to one post, including after replay.
ALTER TABLE raw_responses ADD COLUMN record_scoped boolean NOT NULL DEFAULT false;
DO $$
DECLARE constraint_name text;
BEGIN
  SELECT conname INTO STRICT constraint_name FROM pg_constraint
    WHERE conrelid='raw_responses'::regclass AND contype='c'
      AND pg_get_constraintdef(oid) LIKE '%body_object_sha256 IS NOT NULL%';
  EXECUTE format('ALTER TABLE raw_responses DROP CONSTRAINT %I',constraint_name);
END $$;
ALTER TABLE raw_responses ADD CHECK (body_object_sha256 IS NOT NULL OR transport_error_code IS NOT NULL OR record_scoped);
CREATE TABLE captured_items (
  response_id bigint NOT NULL REFERENCES raw_responses,
  ordinal integer NOT NULL, post_id text NOT NULL, body jsonb NOT NULL,
  PRIMARY KEY(response_id, ordinal)
);
CREATE INDEX captured_items_post ON captured_items(post_id);
ALTER TABLE object_replicas ADD COLUMN retired boolean NOT NULL DEFAULT false;
CREATE TABLE media_rules (
  user_id text NOT NULL REFERENCES users, sha256 text NOT NULL, PRIMARY KEY(user_id,sha256)
);
CREATE TABLE targets (
  handle text PRIMARY KEY, source text NOT NULL, state text NOT NULL DEFAULT 'ready',
  next_sync timestamptz NOT NULL DEFAULT now(), last_success timestamptz
);
CREATE TABLE source_progress (
  scope text PRIMARY KEY, cursor text, seen text[] NOT NULL DEFAULT '{}',
  state text NOT NULL, pages integer NOT NULL DEFAULT 0, updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE OR REPLACE VIEW current_authors AS
SELECT u.user_id AS id,
  (SELECT handle FROM user_snapshots WHERE user_id=u.user_id AND handle IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1) AS handle,
  (SELECT display_name FROM user_snapshots WHERE user_id=u.user_id AND display_name IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1) AS name,
  (SELECT biography FROM user_snapshots WHERE user_id=u.user_id AND biography IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1) AS bio
FROM users u;
CREATE INDEX user_snapshots_latest_idx ON user_snapshots(user_id,snapshot_id DESC);
CREATE INDEX post_versions_selected_search ON post_versions(post_id,version_id);


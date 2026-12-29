-- Keep the observed body in user_snapshots. The small per-UID projection
-- avoids scanning an author's timeline for the last nonempty value per key.
-- Session observations must never enrich a public-only reader's profile.
ALTER TABLE users
    ADD COLUMN fx_profile jsonb,
    ADD COLUMN fx_session_profile jsonb,
    ADD COLUMN fx_profile_checked_at timestamptz;
ALTER TABLE user_snapshots
    ADD COLUMN private_profile boolean NOT NULL DEFAULT false;

CREATE OR REPLACE VIEW current_authors AS
SELECT u.user_id AS id,
  (SELECT handle FROM user_snapshots WHERE user_id=u.user_id AND handle IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1) AS handle,
  (SELECT display_name FROM user_snapshots WHERE user_id=u.user_id AND display_name IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1) AS name,
  (SELECT biography FROM user_snapshots WHERE user_id=u.user_id AND biography IS NOT NULL ORDER BY snapshot_id DESC LIMIT 1) AS bio,
  coalesce(u.fx_session_profile,u.fx_profile) AS profile
FROM users u;

CREATE OR REPLACE VIEW site_reader.current_authors AS
SELECT a.id,a.handle,a.name,a.bio,
       CASE WHEN EXISTS (SELECT FROM xarchive.site_users v
                         WHERE v.id=site_reader.viewer() AND (v.role='admin' OR v.can_view_protected))
            THEN a.profile ELSE u.fx_profile END AS profile
FROM xarchive.current_authors a JOIN xarchive.users u ON u.user_id=a.id
WHERE a.id IN (
    SELECT uid FROM site_reader.subjects
    UNION SELECT author_user_id FROM site_reader.posts
);

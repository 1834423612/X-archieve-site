-- A pin may be known before the corresponding post has been archived.
-- It never enqueues a download or creates an archive item.
CREATE TABLE profile_pins (
    user_id text PRIMARY KEY REFERENCES users(user_id) ON DELETE CASCADE,
    post_id text NOT NULL CHECK (post_id ~ '^[0-9]{1,32}$'),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

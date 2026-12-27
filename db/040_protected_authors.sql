-- Account privacy belongs to a stable UID. A recycled handle cannot transfer
-- a previous owner's status. New protected profiles may predate a user row.
CREATE TABLE protected_authors (
    user_id text PRIMARY KEY CHECK (user_id ~ '^[0-9]{1,32}$'),
    handle text NOT NULL CHECK (handle ~ '^[a-z0-9_]{1,15}$'),
    observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

INSERT INTO protected_authors(user_id,handle,observed_at)
SELECT DISTINCT ON (user_id) user_id,lower(handle),observed_at
FROM remote_accounts
WHERE reason='protected' AND resolved_at IS NULL
  AND user_id ~ '^[0-9]{1,32}$' AND lower(handle) ~ '^[a-z0-9_]{1,15}$'
ORDER BY user_id,observed_at DESC,handle;

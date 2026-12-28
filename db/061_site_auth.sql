-- Archive accounts are independent of both captured profiles and upstream sessions.
CREATE TABLE site_users (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    username text NOT NULL CHECK (username COLLATE "C" ~ '^[A-Za-z0-9_][A-Za-z0-9_.-]{2,31}$'),
    password_hash text NOT NULL,
    role text NOT NULL DEFAULT 'user' CHECK (role IN ('user', 'admin')),
    can_capture_account boolean NOT NULL DEFAULT false,
    can_capture_post boolean NOT NULL DEFAULT false,
    can_delete_post boolean NOT NULL DEFAULT false,
    can_delete_media boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX site_users_username ON site_users (lower(username COLLATE "C"));

CREATE TABLE site_sessions (
    token_hash bytea PRIMARY KEY CHECK (octet_length(token_hash) = 32),
    user_id bigint NOT NULL REFERENCES site_users(id) ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
CREATE INDEX site_sessions_expires ON site_sessions (expires_at);
CREATE INDEX site_sessions_user ON site_sessions (user_id);

CREATE TABLE site_admin_setup (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    code_hash bytea NOT NULL CHECK (octet_length(code_hash) = 32)
);

CREATE TABLE site_auth_attempts (
    bucket bytea PRIMARY KEY,
    hits integer NOT NULL,
    expires_at timestamptz NOT NULL
);
CREATE INDEX site_auth_attempts_expires ON site_auth_attempts (expires_at);

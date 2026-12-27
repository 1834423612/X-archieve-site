-- Authentication is opt-in. Archived records and downloads use the ordinary
-- tables. Store just the information needed to resume an approved page.
ALTER TABLE private_fx_requests ADD COLUMN finished_at timestamptz;
CREATE TABLE private_fx_progress (
    job_id bigint PRIMARY KEY,
    kind text NOT NULL CHECK (kind IN ('timeline','status')),
    subject text NOT NULL,
    author_uid text NOT NULL REFERENCES users(user_id),
    cursor text,
    seen text[] NOT NULL DEFAULT '{}'
);
CREATE TABLE private_fx_items (
    job_id bigint NOT NULL REFERENCES private_fx_progress(job_id) ON DELETE CASCADE,
    post_id text NOT NULL REFERENCES posts(post_id) ON DELETE CASCADE,
    PRIMARY KEY(job_id,post_id)
);
CREATE INDEX private_fx_by_post ON private_fx_items(post_id);

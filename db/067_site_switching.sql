-- Existing browser sessions must start in separate groups, even for one user.
-- Only the selected row has a token that was issued to the browser.
ALTER TABLE site_sessions
    ADD COLUMN browser_id uuid NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN selected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    ADD UNIQUE (browser_id, user_id);

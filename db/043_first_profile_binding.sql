-- Only the first manual lookup of an unresolved handle is unmetered.
-- It still owns an in-flight reservation, and may pause the entire session.
ALTER TABLE private_fx_requests ADD COLUMN binding_handle text
    CHECK (binding_handle ~ '^[a-z0-9_]{1,15}$');
CREATE UNIQUE INDEX private_fx_first_binding ON private_fx_requests(binding_handle)
    WHERE binding_handle IS NOT NULL;
CREATE INDEX private_fx_active_pauses ON private_fx_requests(pause_until)
    WHERE pause_until IS NOT NULL;
CREATE INDEX private_fx_expired_sessions ON private_fx_requests(session_tag)
    WHERE result='session';

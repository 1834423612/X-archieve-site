-- A null pin normally means "use the most recent profile". Explicitly
-- unlinking must survive new approvals and imports without deleting either.
ALTER TABLE site_users
    ADD COLUMN profile_x_unlinked boolean NOT NULL DEFAULT false,
    ADD CONSTRAINT site_profile_unlinked_has_no_pin
        CHECK (NOT profile_x_unlinked OR profile_x_uid IS NULL);

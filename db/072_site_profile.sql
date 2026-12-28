-- Settings are private to the site account and never authorize an X profile.
ALTER TABLE site_users
    ADD COLUMN profile_x_uid text CHECK (profile_x_uid ~ '^[1-9][0-9]{0,19}$'),
    ADD COLUMN show_x_avatar boolean NOT NULL DEFAULT true;

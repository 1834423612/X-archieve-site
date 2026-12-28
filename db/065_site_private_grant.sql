-- Permission to capture public URLs does not grant access to protected archives.
ALTER TABLE site_users ADD COLUMN can_view_protected boolean NOT NULL DEFAULT false;
UPDATE site_users SET can_view_protected=true WHERE role='admin';

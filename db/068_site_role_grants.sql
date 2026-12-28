-- Setup once copied the admin role's effective access into ordinary grants.
-- Existing administrators retain full access through their role. A later
-- demotion must not accidentally inherit those bootstrap permissions.
UPDATE site_users
SET can_capture_account=false, can_capture_post=false, can_delete_post=false,
    can_delete_media=false, can_view_protected=false
WHERE role='admin';

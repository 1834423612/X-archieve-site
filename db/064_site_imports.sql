-- A personal export belongs to the signed-in site member. X ids are not
-- unique across members and never grant access to a shared archive object.
CREATE TABLE site_import_accounts (
    owner_id bigint NOT NULL REFERENCES xarchive.site_users(id) ON DELETE CASCADE,
    uid text NOT NULL CHECK (uid ~ '^[1-9][0-9]{0,19}$'),
    handle text NOT NULL CHECK (handle COLLATE "C" ~ '^[a-zA-Z0-9_]{1,15}$'),
    name text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    linked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (owner_id, uid)
);

CREATE TABLE site_import_entries (
    owner_id bigint NOT NULL,
    uid text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('post','like','bookmark')),
    post_id text NOT NULL CHECK (post_id ~ '^[1-9][0-9]{0,19}$'),
    body text NOT NULL CHECK (length(body) <= 32768),
    published_at timestamptz,
    PRIMARY KEY (owner_id, uid, kind, post_id),
    FOREIGN KEY (owner_id, uid) REFERENCES site_import_accounts ON DELETE CASCADE
);
CREATE INDEX site_import_order ON site_import_entries
    (owner_id, uid, kind, published_at DESC NULLS LAST, length(post_id) DESC, post_id DESC);

CREATE TABLE site_import_media (
    owner_id bigint NOT NULL,
    uid text NOT NULL,
    kind text NOT NULL DEFAULT 'post' CHECK (kind = 'post'),
    post_id text NOT NULL,
    slot smallint NOT NULL CHECK (slot BETWEEN 0 AND 3),
    object_id text CHECK (object_id ~ '^[0-9a-f]{32}$'),
    mime text CHECK (mime IN ('image/jpeg','image/png','image/gif','image/webp','video/mp4')),
    size_bytes bigint NOT NULL DEFAULT 0 CHECK (size_bytes >= 0),
    pending_size bigint NOT NULL DEFAULT 0 CHECK (pending_size >= 0),
    pending_total bigint NOT NULL DEFAULT 0 CHECK (pending_total >= pending_size),
    PRIMARY KEY (owner_id, uid, post_id, slot),
    FOREIGN KEY (owner_id, uid, kind, post_id) REFERENCES site_import_entries ON DELETE CASCADE,
    CHECK ((object_id IS NULL AND mime IS NULL AND size_bytes=0)
        OR (object_id IS NOT NULL AND mime IS NOT NULL AND size_bytes>0))
);

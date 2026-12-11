CREATE TABLE profile_assets (
    user_id text NOT NULL REFERENCES users, role text NOT NULL CHECK(role IN('avatar','banner')),
    source_url text NOT NULL, slot_id bigint NOT NULL UNIQUE REFERENCES media_slots,
    last_response_id bigint NOT NULL REFERENCES raw_responses,
    PRIMARY KEY(user_id,role,source_url)
);
CREATE FUNCTION profile_media(uid text, asset_role text) RETURNS text
LANGUAGE sql STABLE AS $$
    SELECT '/api/media/'||v.variant_id FROM profile_assets a JOIN media_variants v USING(slot_id)
    WHERE a.user_id=uid AND a.role=asset_role AND v.state='verified' AND EXISTS
        (SELECT 1 FROM object_replicas r WHERE r.object_sha256=v.object_sha256 AND r.state='verified' AND NOT retired)
    ORDER BY last_response_id DESC LIMIT 1
$$;

-- Private X archive: PostgreSQL 16+ core schema, revision 1.
-- Apply ONCE to a new database with: psql -v ON_ERROR_STOP=1 -f schema.sql
-- No extensions, public database ports, credentials, or external services required.
-- This file creates structure only. It does not install a collector or download media.
-- 2026-12-11: This remains the v1 BASELINE, not a v2 deletion/GC migration.
-- Implement R2_Media_Lifecycle_Spec.md before enabling local deletion or GC:
-- exclusions, authoritative ownership references, immutable generation keys,
-- upload retirement, deletion outbox, and restore-time exclusion replay.
--
-- Rules enforced by the importer/worker in addition to SQL constraints:
-- * Treat every X user/post ID as a decimal STRING at API/JSON boundaries.
-- * A missing field is NULL/absent; it must not overwrite known data with 0 or ''.
-- * Save response BODY only, never cookies, Authorization, Set-Cookie, HAR request
--   headers, passwords, API keys, or session material. Whitelist request parameters.
-- * A page transaction commits observations + media jobs + checkpoint together.
-- * Never infer deletion from an empty page, 404 alone, or a failed request.
-- * Source deletion/suspension does not delete archived objects or their replicas.
-- * Kept content is immutable during normal collection/replay. An explicit local
--   deletion takes precedence: purge/redact its versions/raw, release ownership,
--   retain a minimal exclusion. This v1 DDL does NOT implement that v2 protocol.
-- * No table uses ON DELETE CASCADE.
-- * A URL is source metadata, never object identity or the archive playback URL.

BEGIN;
CREATE SCHEMA xarchive;
SET LOCAL search_path = xarchive, public;

-- 1. Stable identities. Handles are mutable observations in separate tables.
CREATE TABLE users (
    user_id text PRIMARY KEY CHECK (user_id ~ '^[0-9]+$'),
    source_created_at timestamptz,
    first_observed_at timestamptz NOT NULL DEFAULT now(),
    last_observed_at timestamptz NOT NULL DEFAULT now(),
    CHECK (last_observed_at >= first_observed_at)
);

-- 2. Content-addressed bytes; files themselves live outside PostgreSQL.
-- SHA-256 must be computed from the stored byte sequence (not a jsonb rendering).
CREATE TABLE objects (
    sha256 text PRIMARY KEY CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    size_bytes bigint NOT NULL CHECK (size_bytes >= 0),
    content_type text,
    first_stored_at timestamptz NOT NULL DEFAULT now()
);

-- 3. An object can have multiple independent copies. storage_name is a logical
-- config alias such as r2-primary/nas-backup; credentials belong in a secret store.
-- location_key is an object key or relative path, not a signed URL.
CREATE TABLE object_replicas (
    replica_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    object_sha256 text NOT NULL REFERENCES objects(sha256),
    backend text NOT NULL CHECK (backend IN ('local', 'r2', 'webdav')),
    storage_name text NOT NULL CHECK (length(storage_name) > 0),
    location_key text NOT NULL CHECK (length(location_key) > 0),
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'stored', 'verified', 'missing', 'corrupt', 'failed')),
    verification_method text
        CHECK (verification_method IN ('sha256_readback', 'local_sha256')),
    stored_at timestamptz,
    verified_at timestamptz,
    last_checked_at timestamptz,
    provider_etag text, -- Diagnostic only: multipart ETag is not SHA-256.
    last_error_code text,
    last_error_message text,
    UNIQUE (storage_name, location_key),
    UNIQUE (object_sha256, storage_name, location_key),
    CHECK (state <> 'verified' OR
           (stored_at IS NOT NULL AND verified_at IS NOT NULL AND verification_method IS NOT NULL)),
    CHECK (verification_method IS DISTINCT FROM 'local_sha256' OR backend = 'local')
);
CREATE INDEX object_replicas_readable_idx
    ON object_replicas(object_sha256, storage_name) WHERE state = 'verified';

-- 4. One execution of an adapter. target_user_id may be unknown during lookup.
CREATE TABLE fetch_runs (
    run_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    source_name text NOT NULL,
    source_version text NOT NULL, -- Exact package version or Git commit, not 'latest'.
    target_user_id text REFERENCES users(user_id),
    purpose text NOT NULL
        CHECK (purpose IN ('profile', 'backfill', 'incremental', 'context', 'import', 'recheck')),
    state text NOT NULL DEFAULT 'running'
        CHECK (state IN ('running', 'finished', 'paused', 'failed')),
    started_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    error_code text,
    error_message text,
    CHECK (finished_at IS NULL OR finished_at >= started_at)
);

-- 5. Every fetch/import response has provenance and a content-addressed body.
-- Transport failures with no body may have NULL body_object_sha256.
-- request_parameters must be built from an allowlist (IDs/query/cursor/window).
-- Do not store an entire HTTP request, response headers, or a browser HAR here.
CREATE TABLE raw_responses (
    response_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id bigint NOT NULL REFERENCES fetch_runs(run_id),
    endpoint_name text NOT NULL,
    request_parameters jsonb NOT NULL DEFAULT '{}'::jsonb
        CHECK (jsonb_typeof(request_parameters) = 'object'),
    http_status smallint CHECK (http_status BETWEEN 100 AND 599),
    transport_error_code text,
    body_object_sha256 text REFERENCES objects(sha256),
    body_sanitization_version text NOT NULL,
    captured_at timestamptz NOT NULL DEFAULT now(),
    -- Mutable operational summaries; the original body/provenance is immutable.
    -- For a full audit of repeated parses, add a separate parse_attempts table.
    last_parser_version text,
    last_parse_state text NOT NULL DEFAULT 'pending'
        CHECK (last_parse_state IN ('pending', 'parsed', 'partial', 'failed', 'not_applicable')),
    last_parse_error_count integer NOT NULL DEFAULT 0 CHECK (last_parse_error_count >= 0),
    last_parsed_at timestamptz,
    CHECK (body_object_sha256 IS NOT NULL OR transport_error_code IS NOT NULL),
    CHECK (NOT (request_parameters ?| ARRAY[
        'cookie', 'cookies', 'authorization', 'auth_token', 'ct0', 'password',
        'api_key', 'access_token', 'refresh_token', 'bearer_token'
    ]))
);
-- The top-level key check is defense in depth, not a recursive credential scrubber.
CREATE INDEX raw_responses_run_idx ON raw_responses(run_id, captured_at, response_id);
CREATE INDEX raw_responses_body_idx ON raw_responses(body_object_sha256);

-- 6. Append a profile observation; absent fields remain NULL.
CREATE TABLE user_snapshots (
    snapshot_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id text NOT NULL REFERENCES users(user_id),
    response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    observed_at timestamptz NOT NULL,
    handle text CHECK (handle ~ '^[A-Za-z0-9_]{1,15}$'),
    display_name text,
    biography text,
    location_text text,
    external_url text,
    availability text NOT NULL DEFAULT 'unknown'
        CHECK (availability IN ('unknown', 'available', 'restricted', 'unavailable', 'suspended_confirmed')),
    followers_count bigint CHECK (followers_count >= 0),
    following_count bigint CHECK (following_count >= 0),
    source_post_count bigint CHECK (source_post_count >= 0),
    raw_profile jsonb NOT NULL CHECK (jsonb_typeof(raw_profile) = 'object'),
    UNIQUE (user_id, response_id)
);
CREATE INDEX user_snapshots_user_idx ON user_snapshots(user_id, observed_at DESC, snapshot_id DESC);

-- 7. Observed handle episodes. These dates are observation boundaries, not proven
-- rename times. Do NOT make handle globally unique: handles can be recycled.
CREATE TABLE handle_history (
    history_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id text NOT NULL REFERENCES users(user_id),
    handle text NOT NULL CHECK (handle ~ '^[A-Za-z0-9_]{1,15}$'),
    normalized_handle text GENERATED ALWAYS AS (lower(handle)) STORED,
    first_observed_at timestamptz NOT NULL,
    last_observed_at timestamptz NOT NULL,
    superseded_observed_at timestamptz,
    first_response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    last_response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    UNIQUE (user_id, normalized_handle, first_observed_at),
    CHECK (last_observed_at >= first_observed_at),
    CHECK (superseded_observed_at IS NULL OR superseded_observed_at >= last_observed_at)
);
CREATE INDEX handle_history_lookup_idx ON handle_history(normalized_handle, first_observed_at DESC);

-- 8. A row may be a stub for an unavailable reply/quote/repost target.
-- Native X edits may use different post IDs: keep each ID and connect edit roots.
-- source_created_at is the post's timestamp, never its repost event timestamp.
CREATE TABLE posts (
    post_id text PRIMARY KEY CHECK (post_id ~ '^[0-9]+$'),
    author_user_id text REFERENCES users(user_id),
    source_created_at timestamptz,
    source_created_at_provenance text NOT NULL DEFAULT 'unknown'
        CHECK (source_created_at_provenance IN ('reported', 'archive_manifest', 'snowflake_inferred', 'unknown')),
    edit_root_post_id text REFERENCES posts(post_id) DEFERRABLE INITIALLY DEFERRED,
    selected_version_id bigint,
    is_stub boolean NOT NULL DEFAULT true,
    availability text NOT NULL DEFAULT 'unknown'
        CHECK (availability IN ('unknown', 'available', 'restricted', 'unavailable', 'deleted_confirmed')),
    availability_checked_at timestamptz,
    availability_evidence_response_id bigint REFERENCES raw_responses(response_id),
    first_observed_at timestamptz NOT NULL DEFAULT now(),
    last_observed_at timestamptz NOT NULL DEFAULT now(),
    CHECK (last_observed_at >= first_observed_at),
    CHECK ((source_created_at IS NULL) = (source_created_at_provenance = 'unknown')),
    CHECK (NOT is_stub OR selected_version_id IS NULL),
    CHECK (availability <> 'deleted_confirmed' OR availability_evidence_response_id IS NOT NULL)
);
CREATE INDEX posts_author_time_idx ON posts(author_user_id, source_created_at DESC, post_id);
CREATE INDEX posts_edit_root_idx ON posts(edit_root_post_id) WHERE edit_root_post_id IS NOT NULL;

-- 9. Local content observations; do not confuse these with native edit IDs.
-- content_sha256 hashes canonical content fields, excluding mutable engagement.
-- Store provider rich-text/note/article fields rather than flattening everything.
-- selected_version_id is chosen explicitly: a later truncated result must not
-- replace an older complete version merely because it was observed later.
CREATE TABLE post_versions (
    version_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    post_id text NOT NULL REFERENCES posts(post_id),
    response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    observed_at timestamptz NOT NULL,
    content_sha256 text NOT NULL CHECK (content_sha256 ~ '^[0-9a-f]{64}$'),
    normalizer_version text NOT NULL,
    full_text text,
    language_tag text,
    is_text_complete boolean, -- NULL means not established, not false/true.
    rich_text jsonb,
    raw_post jsonb NOT NULL CHECK (jsonb_typeof(raw_post) = 'object'),
    source_edit_history_ids jsonb
        CHECK (source_edit_history_ids IS NULL OR jsonb_typeof(source_edit_history_ids) = 'array'),
    UNIQUE (post_id, content_sha256),
    UNIQUE (post_id, version_id)
);
ALTER TABLE posts ADD CONSTRAINT posts_selected_version_fk
    FOREIGN KEY (post_id, selected_version_id)
    REFERENCES post_versions(post_id, version_id) DEFERRABLE INITIALLY DEFERRED;
CREATE INDEX post_versions_post_time_idx ON post_versions(post_id, observed_at DESC, version_id DESC);

-- 10. Create a stub posts row for target_post_id before inserting a relationship.
-- Keep raw evidence and provenance; relations are not inferred from quoted text.
CREATE TABLE post_relations (
    source_post_id text NOT NULL REFERENCES posts(post_id),
    target_post_id text NOT NULL REFERENCES posts(post_id),
    relation_type text NOT NULL CHECK (relation_type IN ('reply_to', 'quote_of', 'repost_of', 'edit_of')),
    response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    observed_at timestamptz NOT NULL,
    PRIMARY KEY (source_post_id, target_post_id, relation_type),
    CHECK (source_post_id <> target_post_id)
);
CREATE INDEX post_relations_target_idx ON post_relations(target_post_id, relation_type, source_post_id);

-- 11. An owner's timeline consists of EVENTS, not only posts they authored.
-- Reposts point to the displayed original; source_event_id preserves a wrapper ID
-- when available. Unknown repost time remains NULL. Never substitute original
-- source_created_at or the fetch time as if it were the repost publication time.
CREATE TABLE timeline_events (
    event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    owner_user_id text NOT NULL REFERENCES users(user_id),
    displayed_post_id text NOT NULL REFERENCES posts(post_id),
    event_kind text NOT NULL CHECK (event_kind IN ('original', 'reply', 'repost')),
    source_event_id text CHECK (source_event_id ~ '^[0-9]+$'),
    dedupe_key text NOT NULL,
    event_at timestamptz,
    event_at_provenance text NOT NULL DEFAULT 'unknown'
        CHECK (event_at_provenance IN ('reported', 'archive_manifest', 'snowflake_inferred', 'unknown')),
    response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    first_observed_at timestamptz NOT NULL,
    last_observed_at timestamptz NOT NULL,
    UNIQUE (owner_user_id, dedupe_key),
    CHECK ((event_at IS NULL) = (event_at_provenance = 'unknown')),
    CHECK (last_observed_at >= first_observed_at)
);
-- Example dedupe keys: post:<post_id>, repost:<wrapper_id>. If the wrapper ID is
-- absent, use an observation-episode key; do not merge distinct historical reposts.
CREATE UNIQUE INDEX timeline_events_source_id_idx
    ON timeline_events(owner_user_id, source_event_id) WHERE source_event_id IS NOT NULL;
CREATE INDEX timeline_events_known_time_idx
    ON timeline_events(owner_user_id, event_at DESC, event_id DESC) WHERE event_at IS NOT NULL;
CREATE INDEX timeline_events_unknown_time_idx
    ON timeline_events(owner_user_id, first_observed_at DESC, event_id DESC) WHERE event_at IS NULL;

-- 12. A logical attachment belongs to one captured post version OR profile snapshot.
-- slot_index preserves order; profile avatar/banner are saved like other media.
CREATE TABLE media_slots (
    slot_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    post_version_id bigint REFERENCES post_versions(version_id),
    user_snapshot_id bigint REFERENCES user_snapshots(snapshot_id),
    slot_index integer NOT NULL CHECK (slot_index >= 0),
    role text NOT NULL CHECK (role IN ('attachment', 'article_image', 'avatar', 'banner', 'card_image', 'preview')),
    media_kind text NOT NULL CHECK (media_kind IN ('image', 'video', 'animated_gif', 'audio', 'subtitle', 'unknown')),
    source_media_id text,
    alt_text text,
    required_for_archive boolean NOT NULL DEFAULT true,
    CHECK (num_nonnulls(post_version_id, user_snapshot_id) = 1)
);
CREATE UNIQUE INDEX media_slots_post_order_idx
    ON media_slots(post_version_id, role, slot_index) WHERE post_version_id IS NOT NULL;
CREATE UNIQUE INDEX media_slots_profile_order_idx
    ON media_slots(user_snapshot_id, role, slot_index) WHERE user_snapshot_id IS NOT NULL;

-- 13. One slot can have original image, best MP4, poster, HLS metadata, etc.
-- Set required_for_slot only on the variants the archive promises to retain.
-- There must be >= 1 required variant before a required slot can be complete.
-- 'verified' also requires media validation in the worker: never accept HTML,
-- an empty file, or an HLS playlist without its complete playback dependencies.
-- Prefer a verified self-contained playback object for an HLS video slot.
CREATE TABLE media_variants (
    variant_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    slot_id bigint NOT NULL REFERENCES media_slots(slot_id),
    variant_key text NOT NULL,
    response_id bigint NOT NULL REFERENCES raw_responses(response_id),
    source_url text,
    source_url_observed_at timestamptz NOT NULL,
    source_content_type text,
    width integer CHECK (width > 0),
    height integer CHECK (height > 0),
    bitrate bigint CHECK (bitrate > 0),
    duration_seconds numeric CHECK (duration_seconds >= 0),
    required_for_slot boolean NOT NULL DEFAULT true,
    state text NOT NULL DEFAULT 'queued'
        CHECK (state IN ('not_selected', 'queued', 'downloading', 'stored', 'verified', 'failed', 'unavailable')),
    object_sha256 text REFERENCES objects(sha256),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    verified_at timestamptz,
    last_error_code text,
    last_error_message text,
    UNIQUE (slot_id, variant_key),
    CHECK (state NOT IN ('stored', 'verified') OR object_sha256 IS NOT NULL),
    CHECK (state <> 'verified' OR verified_at IS NOT NULL),
    CHECK (NOT required_for_slot OR state <> 'not_selected')
);
CREATE INDEX media_variants_pending_idx ON media_variants(state, variant_id)
    WHERE state IN ('queued', 'failed', 'downloading');
CREATE INDEX media_variants_object_idx ON media_variants(object_sha256) WHERE object_sha256 IS NOT NULL;

-- 14. Resume state is scoped to source/adapter/endpoint/user/mode/time window.
-- Bump adapter_epoch when a cursor becomes incompatible after an upgrade.
-- Advance only after the page observations AND their jobs commit successfully.
CREATE TABLE checkpoints (
    checkpoint_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    user_id text NOT NULL REFERENCES users(user_id),
    source_name text NOT NULL,
    adapter_epoch text NOT NULL,
    endpoint_name text NOT NULL,
    -- Hash normalized query/filters; never hash or store session secrets here.
    query_fingerprint text NOT NULL CHECK (query_fingerprint ~ '^[0-9a-f]{64}$'),
    -- Nonsecret logical visibility/session context alias, not a cookie/token.
    access_context_key text NOT NULL CHECK (length(access_context_key) > 0),
    mode text NOT NULL CHECK (mode IN ('backfill', 'incremental', 'context')),
    window_start timestamptz,
    window_end timestamptz, -- Half-open interval [start, end).
    cursor_data jsonb,
    cursor_observed_at timestamptz,
    high_watermark_at timestamptz,
    high_watermark_post_id text CHECK (high_watermark_post_id ~ '^[0-9]+$'),
    last_committed_response_id bigint REFERENCES raw_responses(response_id),
    state text NOT NULL DEFAULT 'pending'
        CHECK (state IN ('pending', 'running', 'endpoint_exhausted', 'blocked', 'invalid_cursor', 'failed')),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE NULLS NOT DISTINCT (user_id, source_name, adapter_epoch, endpoint_name,
                              query_fingerprint, access_context_key, mode, window_start, window_end),
    CHECK ((window_start IS NULL) = (window_end IS NULL)),
    CHECK (window_end IS NULL OR window_end > window_start)
);

-- 15. What was attempted/observed in each time interval. No invented historical
-- percentage and no 'complete' state: endpoint exhaustion is evidence, not proof
-- that every historical post has been discovered. Retain gaps and blocked windows.
CREATE TABLE coverage_windows (
    coverage_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    checkpoint_id bigint NOT NULL REFERENCES checkpoints(checkpoint_id),
    window_start timestamptz NOT NULL,
    window_end timestamptz NOT NULL,
    state text NOT NULL DEFAULT 'unattempted'
        CHECK (state IN ('unattempted', 'in_progress', 'observed', 'endpoint_exhausted', 'blocked', 'failed')),
    observed_unique_posts bigint NOT NULL DEFAULT 0 CHECK (observed_unique_posts >= 0),
    earliest_observed_post_at timestamptz,
    latest_observed_post_at timestamptz,
    last_response_id bigint REFERENCES raw_responses(response_id),
    last_attempt_at timestamptz,
    notes text,
    UNIQUE (checkpoint_id, window_start, window_end),
    CHECK (window_end > window_start),
    CHECK (earliest_observed_post_at IS NULL OR latest_observed_post_at IS NULL OR
           earliest_observed_post_at <= latest_observed_post_at)
);
CREATE INDEX coverage_windows_attention_idx ON coverage_windows(state, last_attempt_at)
    WHERE state IN ('unattempted', 'blocked', 'failed');

-- 16. Durable job queue AND transactional outbox: enqueue alongside observations.
-- No external broker is necessary at this scale. Delivery is at least once.
-- All handlers must be idempotent. lease_token is a fencing counter: a stale
-- worker may not commit results after another worker reclaims the job.
CREATE TABLE jobs (
    job_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job_type text NOT NULL,
    dedupe_key text NOT NULL,
    payload jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    parent_job_id bigint REFERENCES jobs(job_id),
    media_variant_id bigint REFERENCES media_variants(variant_id),
    object_sha256 text REFERENCES objects(sha256),
    state text NOT NULL DEFAULT 'ready'
        CHECK (state IN ('ready', 'leased', 'succeeded', 'paused', 'dead_letter')),
    priority smallint NOT NULL DEFAULT 100,
    run_after timestamptz NOT NULL DEFAULT now(),
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts integer NOT NULL DEFAULT 5 CHECK (max_attempts > 0),
    lease_owner text,
    lease_until timestamptz,
    lease_token bigint NOT NULL DEFAULT 0 CHECK (lease_token >= 0),
    last_error_code text,
    last_error_message text,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_type, dedupe_key),
    CHECK ((state = 'leased') = (lease_owner IS NOT NULL AND lease_until IS NOT NULL)),
    CHECK ((lease_owner IS NULL) = (lease_until IS NULL))
);
CREATE INDEX jobs_ready_idx ON jobs(priority, run_after, job_id) WHERE state = 'ready';
CREATE INDEX jobs_expired_lease_idx ON jobs(lease_until, job_id) WHERE state = 'leased';

-- Verified status alone is insufficient: require an actually verified copy.
-- A replica-health job must mark a lost/corrupt copy before this view can reflect
-- the loss. No SQL view can discover missing physical files by itself.
CREATE VIEW media_slot_completion AS
SELECT s.slot_id, s.post_version_id, s.user_snapshot_id, s.required_for_archive,
       count(v.variant_id) FILTER (WHERE v.required_for_slot) AS required_variants,
       count(v.variant_id) FILTER (
           WHERE v.required_for_slot AND v.state = 'verified'
             AND EXISTS (SELECT 1 FROM object_replicas r
                         WHERE r.object_sha256 = v.object_sha256 AND r.state = 'verified')
       ) AS verified_required_variants,
       (count(v.variant_id) FILTER (WHERE v.required_for_slot) > 0
        AND count(v.variant_id) FILTER (WHERE v.required_for_slot) =
            count(v.variant_id) FILTER (
                WHERE v.required_for_slot AND v.state = 'verified'
                  AND EXISTS (SELECT 1 FROM object_replicas r
                              WHERE r.object_sha256 = v.object_sha256 AND r.state = 'verified')
            )) AS is_complete
FROM media_slots s
LEFT JOIN media_variants v ON v.slot_id = s.slot_id
GROUP BY s.slot_id, s.post_version_id, s.user_snapshot_id, s.required_for_archive;

-- This view measures ONLY discovered required slots, across captured versions.
-- Zero discovered slots => NULL percentage (not an assertion of 100% history).
CREATE VIEW discovered_post_media_progress AS
SELECT p.post_id,
       count(c.slot_id) FILTER (WHERE c.required_for_archive) AS discovered_required_slots,
       count(c.slot_id) FILTER (WHERE c.required_for_archive AND c.is_complete) AS verified_required_slots,
       round(100.0 * count(c.slot_id) FILTER (WHERE c.required_for_archive AND c.is_complete)
             / NULLIF(count(c.slot_id) FILTER (WHERE c.required_for_archive), 0), 2)
           AS discovered_media_percent
FROM posts p
LEFT JOIN post_versions pv ON pv.post_id = p.post_id
LEFT JOIN media_slot_completion c ON c.post_version_id = pv.version_id
GROUP BY p.post_id;

COMMIT;

-- KEYSET TIMELINE EXAMPLE (bind parameters; IDs returned to JavaScript as strings):
-- SELECT e.event_id::text, e.event_kind, e.event_at, e.event_at_provenance,
--        p.post_id, p.source_created_at, v.full_text, v.rich_text
-- FROM xarchive.timeline_events e
-- JOIN xarchive.posts p ON p.post_id = e.displayed_post_id
-- LEFT JOIN xarchive.post_versions v ON v.version_id = p.selected_version_id
-- WHERE e.owner_user_id = $1 AND e.event_at IS NOT NULL
--   AND (e.event_at, e.event_id) < ($2::timestamptz, $3::bigint)
-- ORDER BY e.event_at DESC, e.event_id DESC LIMIT 50;
-- Omit the tuple predicate for the first page. Display unknown-time events in a
-- separately labeled section ordered by first_observed_at/event_id; do not COALESCE
-- unknown repost times to the original post time. Pinning is separate UI metadata.

-- JOB CLAIM EXAMPLE (short transaction; do work AFTER committing the lease):
-- WITH candidate AS (
--   SELECT job_id FROM xarchive.jobs
--   WHERE attempts < max_attempts AND
--         ((state = 'ready' AND run_after <= now()) OR
--          (state = 'leased' AND lease_until < now()))
--   ORDER BY priority, run_after, job_id
--   FOR UPDATE SKIP LOCKED LIMIT 1
-- )
-- UPDATE xarchive.jobs j SET state = 'leased', lease_owner = $1,
--   lease_until = now() + interval '5 minutes', lease_token = lease_token + 1,
--   attempts = attempts + 1, updated_at = now()
-- FROM candidate c WHERE j.job_id = c.job_id RETURNING j.*;
--
-- HEARTBEAT/COMPLETION must check job_id + lease_owner + lease_token + unexpired
-- lease. On success set state='succeeded', lease_owner=NULL, lease_until=NULL.
-- On retry set state='ready', clear lease, and set run_after using exponential
-- backoff plus jitter/Retry-After. At attempts >= max_attempts use dead_letter.
-- A reaper must also move expired leased jobs at max_attempts to dead_letter;
-- otherwise those jobs are intentionally ineligible for further claims.
-- Do not put credentials in jobs.payload, error text, dedupe keys, or raw bodies.
-- Recurring fetch dedupe keys include the scheduled window/run, while a media
-- download key can be media-variant:<id>. Existing completed jobs are not a reason
-- to stop an entire historical backfill after seeing a single duplicate post.

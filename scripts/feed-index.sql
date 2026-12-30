-- Optional online installation. Run once in autocommit mode, outside a transaction.
-- NULL dates must remain after dated events even when sorting newest first.
CREATE INDEX CONCURRENTLY IF NOT EXISTS timeline_events_latest_idx
    ON xarchive.timeline_events (coalesce(event_at, '-infinity'::timestamptz) DESC, event_id DESC);

-- Allow a profile to seek within just this owner's timeline, including
-- undated reposts. Cover page keys and counts without indexing post bodies.
CREATE INDEX CONCURRENTLY IF NOT EXISTS timeline_events_owner_latest_idx
    ON xarchive.timeline_events (owner_user_id, coalesce(event_at, '-infinity'::timestamptz) DESC, event_id DESC)
    INCLUDE (event_kind, displayed_post_id, event_at, first_observed_at);

-- Profile counts can rule out missing versions by probing only this sparse
-- set. The index contains no text, media or complete posts.
CREATE INDEX CONCURRENTLY IF NOT EXISTS posts_unselected_id_idx
    ON xarchive.posts (post_id) WHERE selected_version_id IS NULL;

-- Optional online installation. Run once in autocommit mode, outside a transaction.
-- NULL dates must remain after dated events even when sorting newest first.
CREATE INDEX CONCURRENTLY IF NOT EXISTS timeline_events_latest_idx
    ON xarchive.timeline_events (coalesce(event_at, '-infinity'::timestamptz) DESC, event_id DESC);

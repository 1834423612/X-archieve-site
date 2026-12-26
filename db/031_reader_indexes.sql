CREATE INDEX IF NOT EXISTS timeline_events_display_idx ON timeline_events(displayed_post_id,event_id);
CREATE INDEX IF NOT EXISTS timeline_events_archived_idx ON timeline_events(first_observed_at DESC,event_id DESC);

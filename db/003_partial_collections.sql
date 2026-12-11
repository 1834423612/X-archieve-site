-- Personal export files may contain the text and post ID without an author.
ALTER TABLE timeline_events ALTER COLUMN owner_user_id DROP NOT NULL;
CREATE UNIQUE INDEX unknown_owner_event_idx ON timeline_events(dedupe_key) WHERE owner_user_id IS NULL;

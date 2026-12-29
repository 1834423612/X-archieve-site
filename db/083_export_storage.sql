-- A missing key means a pre-existing local ZIP or an export not published yet.
ALTER TABLE reading_exports
    ADD COLUMN r2_bucket text,
    ADD COLUMN r2_key text,
    ADD CONSTRAINT reading_export_storage CHECK (
        (r2_bucket IS NULL AND r2_key IS NULL) OR
        (r2_bucket IS NOT NULL AND r2_bucket <> '' AND r2_key IS NOT NULL AND
         r2_key ~ ('^offline-packages/' || export_id::text || '/[a-f0-9]{32}[.]zip$'))
    );
CREATE INDEX reading_exports_cleaned ON reading_exports(cleaned_at) WHERE cleaned_at IS NOT NULL;

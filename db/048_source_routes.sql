-- Active cursors remain in private_fx_progress. Park a route's own position
-- when moving to another listing. No existing grant is opened or resumed.
ALTER TABLE private_fx_progress
    DROP CONSTRAINT private_fx_progress_listing_check,
    ADD CONSTRAINT private_fx_progress_listing_check CHECK (listing IN
        ('replies','profile_replies','statuses','profile_statuses','media','articles','profile_articles')),
    ADD COLUMN parked jsonb NOT NULL DEFAULT '{}' CHECK (jsonb_typeof(parked) = 'object');

ALTER TABLE private_fx_runs
    DROP CONSTRAINT private_fx_runs_listing_check,
    ADD CONSTRAINT private_fx_runs_listing_check CHECK (listing IN
        ('replies','profile_replies','statuses','profile_statuses','media','articles','profile_articles')),
    ADD COLUMN rechecking boolean NOT NULL DEFAULT false,
    ADD COLUMN fallback_listing text CHECK (fallback_listing IN
        ('statuses','profile_statuses','media','articles','profile_articles'));

ALTER TABLE timeline_health
    DROP CONSTRAINT timeline_health_route_check,
    ADD CONSTRAINT timeline_health_route_check CHECK (route IN ('replies','statuses','media','articles'));

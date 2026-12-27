-- Keep single-post grants disjoint from account grants even after a restart.
ALTER TABLE private_fx_runs DROP CONSTRAINT private_fx_runs_listing_check;
UPDATE private_fx_runs SET listing='status' WHERE kind='status';
ALTER TABLE private_fx_runs ADD CONSTRAINT private_fx_runs_listing_check CHECK (
    (kind='timeline' AND listing IN ('replies','profile_replies','statuses',
         'profile_statuses','media','articles','profile_articles'))
 OR (kind='status' AND listing IN ('status','by_id','by_rest_ids','by_ids'))
);

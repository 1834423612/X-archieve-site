-- An upstream label belongs to a specific reply edge, not to the author.
-- Never mutate the selected text/media version merely to add a label.
CREATE TABLE reply_labels (
    post_id text NOT NULL,
    parent_id text NOT NULL,
    relation_type text NOT NULL DEFAULT 'reply_to' CHECK (relation_type='reply_to'),
    label text NOT NULL CHECK (label='probable_spam'),
    evidence text NOT NULL CHECK (evidence IN ('item','prompt')),
    observed_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (post_id,parent_id),
    FOREIGN KEY (post_id,parent_id,relation_type)
        REFERENCES post_relations(source_post_id,target_post_id,relation_type) ON DELETE CASCADE
);

-- Short lived work, separate from conversation cursors, retry states and exports.
-- Only the issuing pool can open a ticket. Consume it once, retaining the
-- fingerprint until expiry so the same expansion cannot run in a loop.
CREATE TABLE reply_expansions (
    post_id text NOT NULL REFERENCES posts(post_id) ON DELETE CASCADE,
    fingerprint text NOT NULL CHECK (fingerprint ~ '^[0-9a-f]{64}$'),
    job_id bigint NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    scope text NOT NULL REFERENCES source_progress(scope) ON DELETE CASCADE,
    ranking text NOT NULL CHECK (ranking IN ('likes','recency')),
    kind text NOT NULL CHECK (kind IN ('probable_spam','more_threads','more_replies')),
    ticket text CHECK (ticket ~ '^p1[.][A-Za-z0-9_-]+$' AND length(ticket) BETWEEN 51 AND 6003),
    depth smallint NOT NULL DEFAULT 1,
    attempts smallint NOT NULL DEFAULT 0,
    lease_token integer NOT NULL DEFAULT 0,
    lease_until timestamptz,
    run_after timestamptz NOT NULL DEFAULT now(),
    expires_at timestamptz NOT NULL DEFAULT now() + interval '23 hours 55 minutes',
    PRIMARY KEY (post_id, fingerprint)
);
CREATE INDEX reply_expansions_ready ON reply_expansions (run_after, post_id, fingerprint)
    WHERE ticket IS NOT NULL;
CREATE INDEX reply_expansions_active ON reply_expansions (lease_until) WHERE lease_until IS NOT NULL;
CREATE INDEX reply_expansions_expire ON reply_expansions (expires_at);
CREATE INDEX reply_expansions_job ON reply_expansions (job_id);
CREATE INDEX reply_expansions_scope ON reply_expansions (scope);

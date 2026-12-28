-- One anonymous traversal per stable author/list, shared by concurrent scan scopes.
-- Never write these cursors into source_progress (the official checkpoint).
CREATE TABLE public_mirror_progress (
    user_id text NOT NULL,
    route text NOT NULL CHECK (route IN ('statuses','media','articles')),
    checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    retry_at timestamptz NOT NULL,
    page jsonb,
    head text[] NOT NULL DEFAULT '{}',
    failures integer NOT NULL DEFAULT 0,
    idle_rounds integer NOT NULL DEFAULT 0,
    PRIMARY KEY (user_id, route)
);

-- Old checks contain no page outcome. Stagger the transition and keep any
-- still-valid in-flight cursors. Never guess that an old first page was complete.
INSERT INTO public_mirror_progress(user_id,route,checked_at,retry_at,page)
SELECT s.user_id,coalesce(active.route,'statuses'),s.checked_at,
       CASE WHEN active.page IS NOT NULL THEN s.checked_at ELSE s.checked_at+interval '30 minutes' END,
       active.page
FROM public_supplements s LEFT JOIN LATERAL (
    SELECT CASE WHEN j.payload->>'profileRoute'='media' THEN 'media' ELSE 'statuses' END AS route,
           j.payload->'supplementPage' AS page
    FROM jobs j JOIN targets t ON t.handle=j.payload->>'handle'
    WHERE j.job_type='timeline' AND j.state IN ('ready','leased')
      AND j.payload ? 'supplementPage' AND t.user_id=s.user_id
      AND s.checked_at>now()-interval '15 minutes'
    ORDER BY j.updated_at DESC LIMIT 1
) active ON true;

-- An explicit Retry-After blocks the same public target on either lane.
-- Other targets can use the healthy host while the affected host is closed.
CREATE TABLE public_target_holds (
    provider text NOT NULL REFERENCES provider_cooldowns(provider) ON DELETE CASCADE,
    target text NOT NULL,
    retry_at timestamptz NOT NULL,
    PRIMARY KEY (target,provider)
);

-- A manually submitted URL may have only a post ID. As soon as its author
-- is known, use the same lease identity as the author's timeline.
CREATE FUNCTION public_job_owner(request jsonb) RETURNS text LANGUAGE SQL STABLE AS $$
    SELECT coalesce(request->>'anchorUserId',request->>'userId',request->>'checkpointOwner',
        CASE WHEN request->>'id' IS NOT NULL THEN
            (SELECT author_user_id FROM posts WHERE post_id=request->>'id')
        WHEN request->>'handle' IS NOT NULL THEN
            (SELECT user_id FROM targets WHERE handle=request->>'handle') END)
$$;

CREATE FUNCTION public_hold_until(request jsonb) RETURNS timestamptz LANGUAGE SQL STABLE AS $$
    SELECT max(retry_at) FROM public_target_holds
    WHERE request->>'source'='fxembed' AND retry_at>now() AND target IN (
        'post:'||(request->>'id'), 'handle:'||coalesce(request->>'handle',request->>'replyHandle'),
        'uid:'||public_job_owner(request))
$$;

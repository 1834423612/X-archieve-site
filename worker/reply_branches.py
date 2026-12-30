"""Pool-only, single-page expansion of public conversation branches.

These leases never mutate the parent job. The pool claimant already holds the
same short scheduling lock as foreground claims. At most one idle slot is
borrowed, with no row or advisory lock held during upstream I/O.
"""

from . import (
    pool_client,
    pool_limits,
    provider_limit,
    public_recovery,
    reply_queue,
    sources,
)
from .ingest import guard
from .media import UpstreamError


def label(db, labels, archived):
    records = [
        (pid, parent, evidence)
        for (pid, parent), evidence in labels.items()
        if pid in archived
    ]
    if not records:
        return
    db.execute(
        """INSERT INTO reply_labels(post_id,parent_id,label,evidence)
           SELECT l.pid,l.parent,'probable_spam',l.evidence
           FROM unnest(%s::text[],%s::text[],%s::text[]) l(pid,parent,evidence)
           JOIN post_relations r ON r.source_post_id=l.pid AND r.target_post_id=l.parent
             AND r.relation_type='reply_to'
           WHERE NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id IN (l.pid,l.parent))
           ON CONFLICT (post_id,parent_id) DO UPDATE SET evidence='item',observed_at=now()
           WHERE reply_labels.evidence='prompt' AND excluded.evidence='item'""",
        tuple(map(list, zip(*records))),
    )


def enqueue(db, job_id, scope, target, conversation, depth):
    if not conversation.branches or not reply_queue.limit() or depth > 24:
        return
    db.execute(
        """INSERT INTO reply_expansions(post_id,fingerprint,job_id,scope,ranking,kind,ticket,depth)
           SELECT %s,branch.key,%s,%s,%s,branch.kind,branch.ticket,%s
           FROM unnest(%s::text[],%s::text[],%s::text[]) branch(key,kind,ticket)
           WHERE EXISTS (SELECT FROM posts WHERE post_id=%s AND NOT is_stub AND availability='available')
             AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=%s)
           LIMIT greatest(0,256 - (SELECT count(*) FROM reply_expansions WHERE post_id=%s))
           ON CONFLICT DO NOTHING""",
        (
            target,
            job_id,
            scope,
            conversation.ranking,
            depth,
            *map(list, zip(*conversation.branches)),
            target,
            target,
            target,
        ),
    )


def expire(db):
    db.execute(
        """DELETE FROM reply_expansions WHERE (post_id,fingerprint) IN (
             SELECT post_id,fingerprint FROM reply_expansions WHERE expires_at<=now()
                OR (lease_until<=now() AND attempts>=1)
             ORDER BY expires_at LIMIT 512 FOR UPDATE SKIP LOCKED
           )"""
    )


def claim(db):
    if not reply_queue.limit():
        return None
    # Do not contend with the foreground pool's first recovery probe.
    row = db.execute(
        """WITH pick AS (
             SELECT b.post_id,b.fingerprint FROM reply_expansions b
             JOIN jobs j USING (job_id)
             WHERE b.ticket IS NOT NULL AND b.run_after<=now() AND b.expires_at>now()
               AND (b.lease_until IS NULL OR (b.lease_until<=now() AND b.attempts=0))
               AND j.state='succeeded' AND j.job_type='status' AND j.payload->>'source'='fxembed'
               AND j.payload->>'id'=b.post_id
               AND NOT EXISTS (SELECT FROM reply_expansions WHERE lease_until>clock_timestamp())
               AND NOT EXISTS (SELECT FROM provider_cooldowns
                   WHERE provider=ANY(%s) AND retry_at>now()-interval '45 seconds')
               AND NOT EXISTS (SELECT FROM public_target_holds WHERE retry_at>now()
                   AND target IN ('post:'||b.post_id, 'uid:'||public_job_owner(j.payload),
                                  'handle:'||coalesce(j.payload->>'replyHandle',j.payload->>'handle')))
               AND NOT EXISTS (SELECT FROM jobs a WHERE a.state='leased' AND a.lease_until>now()
                   AND a.job_type IN ('status','timeline','window','poll_refresh')
                   AND (a.payload->>'id'=b.post_id OR public_job_owner(a.payload)=public_job_owner(j.payload)))
             ORDER BY b.run_after,b.post_id,b.fingerprint LIMIT 1 FOR UPDATE OF b SKIP LOCKED
           )
           UPDATE reply_expansions b SET lease_until=clock_timestamp()+interval '3 minutes',
              lease_token=b.lease_token+1,attempts=b.attempts+(b.lease_until IS NOT NULL)::int
           FROM pick q,jobs j WHERE (b.post_id,b.fingerprint)=(q.post_id,q.fingerprint)
             AND j.job_id=b.job_id
           RETURNING b.job_id,b.fingerprint AS "_replyBranch",b.lease_token,b.scope,b.post_id,b.depth,
                     b.ranking,j.payload,'leased' AS state,'status' AS job_type""",
        ([pool_limits.POOL, *pool_limits.keys("conversation")],),
    ).fetchone()
    return row


def _key(job):
    return job["post_id"], job["_replyBranch"], job["job_id"], job["lease_token"]


def _eligible(db, job):
    row = db.execute(
        """SELECT b.ticket,p.author_user_id,s.reply_ids,s.direct_reply_ids,s.reported_replies,s.endpoint
           FROM reply_expansions b JOIN jobs j USING (job_id) JOIN source_progress s USING (scope)
           JOIN posts p ON p.post_id=b.post_id
           WHERE b.post_id=%s AND b.fingerprint=%s AND b.job_id=%s AND b.lease_token=%s
             AND b.lease_until>clock_timestamp() AND b.expires_at>clock_timestamp()
             AND j.state='succeeded' AND j.payload->>'source'='fxembed' AND j.payload->>'id'=b.post_id
             AND NOT j.payload ?| ARRAY['loginRequired','requiresLogin','sourceRefused','privateUid','mark']
             AND j.payload->'capturePolicy'->>'comments' IS DISTINCT FROM 'false'
             AND b.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
             AND s.mode='status' AND s.target=b.post_id AND s.provider='fxembed'
             AND p.availability='available' AND p.author_user_id IS NOT NULL
             AND NOT EXISTS (SELECT FROM targets t WHERE t.user_id=p.author_user_id AND
                (t.capture_policy->>'comments'='false' OR t.source<>'fxembed' OR t.state='disabled'))""",
        _key(job),
    ).fetchone()
    if (
        row
        and reply_queue.limit()
        and pool_client.enabled()
        and public_recovery.still_public(db, job["job_id"])
    ):
        return row
    return None


def finish(db, job, exc=None):
    # One retry for transient transport errors. A cooldown never consumes it.
    # A denied/deleted/expired continuation is terminal only for this branch.
    waiting = isinstance(exc, provider_limit.Waiting)
    if isinstance(exc, UpstreamError):
        retry = exc.status in (408, 425, 429) or 500 <= exc.status < 600
    else:
        retry = waiting or sources.can_try_alternative(exc)
    db.execute(
        """UPDATE reply_expansions SET lease_until=NULL,
             ticket=CASE WHEN %s AND (attempts<1 OR %s) THEN ticket END,
             attempts=attempts+%s,run_after=greatest(%s,clock_timestamp()+make_interval(secs=>%s))
           WHERE post_id=%s AND fingerprint=%s AND job_id=%s AND lease_token=%s AND lease_until IS NOT NULL""",
        (
            retry,
            waiting,
            int(retry and not waiting),
            exc.until if waiting else None,
            max(30, exc.retry_after or 0) if isinstance(exc, UpstreamError) else 30,
            *_key(job),
        ),
    )


def run(db, job, capture):
    context = _eligible(db, job)
    if context is None:
        finish(db, job)
        return
    target = job["post_id"]
    previous = set(context["reply_ids"] or ())
    conversation = sources.Conversation(
        job["ranking"], previous=previous, automatic=True, single_source=True
    )
    cursor = pool_client.PoolPage(target, job["ranking"], context["ticket"])
    with sources.pool_primary():
        try:
            items, _ = sources.fetch_page(
                "fxembed", "status", target, cursor, conversation=conversation
            )
        except sources.PartialPage as partial:
            # Keep valid public siblings, never promote a malformed branch
            # into the ordinary pending/repair queues.
            items = partial.items
    guard(db)
    current = _eligible(db, job)
    if (
        current is None
        or current["author_user_id"] != context["author_user_id"]
        or any(
            i["id"] == target
            and not i.get("_context")
            and (i.get("author") or {}).get("id") != current["author_user_id"]
            for i in items
        )
    ):
        finish(db, job)
        return
    # Missing/excluded parents no longer authorize new descendants.
    if previous != set(current["reply_ids"] or ()):
        finish(db, job)
        return
    capture(
        db,
        job["scope"],
        target,
        conversation,
        current,
        items,
        None,
        profile_ids=set(),
        job_id=job["job_id"],
        branch_depth=job["depth"],
    )
    finish(db, job)

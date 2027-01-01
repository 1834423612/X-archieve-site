"""Evidence for a bounded incremental listing, shared by verified public readers."""

from time import time

from .ingest import digest


def shifted(head, missing, latest):
    return (head and len(head) == 6 and missing == head[:1] and latest and len(latest) == 6
            and latest[0] not in head and latest[1:] == head[1:])


def witness(job_id, uid, route, head, latest, pages):
    # Bind to this walk and the exact two distinct page sets. No post text,
    # cursor, or account credential needs to cross an issuer boundary.
    return digest([job_id, uid, route, head, latest, pages])


def keep_tail(payload, head, events):
    """Retain at most one short suffix for a possible second-page check."""
    if (payload.get("boundaryPair") and 6 <= len(events) <= 40 and len(events) == len(set(events))
            and shifted(head, sorted(set(head) - set(events)), events[:6])):
        payload["boundaryTail"] = events[6:]


def _legacy_repost(db, job, uid, route, head, missing, events, history, latest, rows):
    """A missing repost without an event ID cannot be dated from its original.

    Use the previous completed scan's full second page instead. Require an
    otherwise unchanged ordered head, a genuinely newer entry and all of the
    other events independently attributed to this owner before the run.
    """
    payload = job["payload"]
    if (not latest or len(latest) != 6 or latest[0] in head or latest[0] in events
            or latest[1:] != [v for v in head if v != missing]
            or not history or len(history) != 2 or history[0] == history[1]
            or history[1] != digest(sorted(events))
            or payload.get("forceNext") or payload.get("source") != "fxembed"
            or payload.get("checkpointOwner", uid) != uid):
        return False
    dates = {r["source_event_id"]: r["event_at"] for r in rows}
    if (set(dates) != set(latest[1:] + events)
            or min(dates[x] for x in latest[1:]) <= max(dates[x] for x in events)):
        return False
    # Bounded by jobs_timeline_target. A missing record, policy change or
    # pruned history simply leaves the normal continuation intact.
    return db.execute("""
        WITH prior AS MATERIALIZED (
            SELECT state,payload,updated_at,dedupe_key,parent_job_id FROM jobs
            WHERE job_type='timeline' AND payload->>'handle'=%(handle)s AND job_id<%(job)s
            ORDER BY job_id DESC LIMIT 32
        )
        SELECT FROM targets t
        JOIN timeline_events old ON old.owner_user_id=t.user_id AND old.displayed_post_id=%(missing)s
        JOIN posts original ON original.post_id=old.displayed_post_id
        JOIN timeline_events next ON next.owner_user_id=t.user_id AND next.source_event_id=%(new)s
        JOIN posts newer ON newer.post_id=next.displayed_post_id AND newer.author_user_id=t.user_id
        WHERE t.handle=%(handle)s AND t.user_id=%(uid)s AND t.source='fxembed' AND t.state='syncing'
          AND t.capture_policy->'repost' IS DISTINCT FROM 'false'::jsonb
          AND old.event_kind='repost' AND old.source_event_id IS NULL AND old.event_at IS NULL
          AND old.first_observed_at<%(start)s AND original.author_user_id<>t.user_id
          AND NOT original.is_stub AND original.availability='available'
          AND next.source_event_id=next.displayed_post_id AND next.event_at>%(newest)s
          AND (next.event_kind='original' OR (%(route)s='replies' AND next.event_kind='reply'))
          AND NOT newer.is_stub AND newer.availability='available'
          AND NOT EXISTS (SELECT FROM exclusions WHERE post_id IN (%(missing)s,%(new)s))
          AND EXISTS (
              SELECT FROM prior j JOIN source_progress p ON p.scope=(j.payload->>'scope')||':fxembed'
              WHERE j.state='succeeded' AND j.updated_at<%(start)s AND p.updated_at<%(start)s
                AND j.parent_job_id IS NULL AND j.dedupe_key=j.payload->>'scope'
                AND coalesce(j.payload->>'checkpointOwner',t.user_id)=t.user_id
                AND j.payload->>'source'='fxembed' AND j.payload->>'anchorUserId'=t.user_id
                AND j.payload->>'userId'=t.user_id AND j.payload->>'headRoute'=%(route)s
                AND j.payload->>'profileRoute'=%(route)s AND j.payload->'recent'='true'::jsonb
                AND j.payload->'listedStatuses'='true'::jsonb
                AND j.payload->'matchedAnchors'='true'::jsonb AND j.payload->'anchors'='[]'::jsonb
                AND NOT j.payload ?| ARRAY['skippedAnchor','privateUid','publicReview','byHandle','recoveryRoute',
                                           'coverageFollowup','coverageReview','anchorPostId','stallRetried']
                AND jsonb_typeof(j.payload->'pageHistory')='array'
                AND j.payload->'pageHistory'->2 IS NULL
                AND j.payload->'pageHistory'->>0<>%(signature)s
                AND j.payload->'listingHeads'->(%(route)s::text)=to_jsonb(%(head)s::text[])
                AND j.payload->'pageHistory'->>1=%(signature)s
                AND p.target=t.handle AND p.provider='fxembed' AND p.mode='timeline'
                AND p.endpoint='fxembed-v2-profile-'||%(route)s AND p.state='recent_scan' AND p.pages=2)
        LIMIT 1""", {
        "job": job["job_id"], "handle": payload["handle"], "uid": uid, "route": route,
        "new": latest[0], "missing": missing, "start": job["created_at"], "newest": max(dates.values()),
        "head": head, "signature": history[1],
    }).fetchone() is not None


def crossed(db, job, uid, route, head, missing, events, *, pair=None, tail=None, history=None, peer_head=None):
    """Certify a gap for incremental sync only. Never infer a deletion."""
    payload = job["payload"]
    if (not head or len(head) != 6 or len(missing) != 1 or not 6 <= len(events) <= 40
            or not job.get("created_at")
            or payload.get("anchorUserId") != uid or payload.get("userId") != uid
            or route not in ("replies", "statuses") or not payload.get("recent")
            or any(payload.get(key) for key in ("backlog", "recoveryRoute", "publicReview", "anchorPostId",
                   "coverageReview", "coverageFollowup", "byHandle", "privateUid", "recheckPartial",
                   "requiresLogin", "loginRequired", "sourceRefused", "window", "stallRetried"))):
        return False
    ids = head + events
    fresh = None
    if missing[0] not in head[1:-1]:
        # A missing newest post has no upper boundary. Only accept an actual
        # newer replacement and a prior, independent, complete pair of pages.
        # Verify the entire ordered suffix, not just the visible six.
        latest = payload.get("listingHeads", {}).get(route)
        if (not pair or pair.get("until", 0) < time() or tail is None or len(tail) > 34
                or not history or len(history) != 2 or not shifted(head, missing, latest)
                or payload.get("coverageCheck") or payload.get("forceNext")
                or pair.get("proof") != witness(job["job_id"], uid, route, head, latest, history)):
            return False
        fresh = latest[0]
        ids = [fresh, *head, *tail, *events]
    if len(set(ids)) != len(ids):
        return False
    rows = db.execute(
        """SELECT e.source_event_id,e.event_at FROM timeline_events e
           JOIN posts p ON p.post_id=e.displayed_post_id AND p.author_user_id=e.owner_user_id
           WHERE e.owner_user_id=%s AND e.source_event_id=ANY(%s)
             AND e.source_event_id=e.displayed_post_id
             AND (e.first_observed_at<%s) = (e.source_event_id IS DISTINCT FROM %s)
             AND e.event_at IS NOT NULL AND (e.event_kind='original' OR (%s AND e.event_kind='reply'))
             AND NOT p.is_stub AND p.availability='available'
             AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
           ORDER BY e.event_at DESC""",
        (uid, ids, job["created_at"], fresh, route == "replies"),
    ).fetchall()
    if fresh is None and len(rows) == len(ids) - 1:
        latest = peer_head if peer_head is not None else payload.get("listingHeads", {}).get(route)
        return _legacy_repost(db, job, uid, route, head, missing[0], events, history, latest, rows)
    return [r["source_event_id"] for r in rows] == ids and len({r["event_at"] for r in rows}) == len(ids)

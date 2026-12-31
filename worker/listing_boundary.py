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


def crossed(db, job, uid, route, head, missing, events, *, pair=None, tail=None, history=None):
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
    return [r["source_event_id"] for r in rows] == ids and len({r["event_at"] for r in rows}) == len(ids)

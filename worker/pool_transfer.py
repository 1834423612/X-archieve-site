"""Keep only the authenticated list's own opaque checkpoint and short-lived priority."""

from time import time

from psycopg import sql

from . import listing_boundary, pool_limits, source_admission, source_schedule
from .ingest import digest
from .pool_client import PoolPage, articles_enabled, valid_ticket

_TICKET = sql.SQL(pool_limits.valid_ticket("jobs.payload->'pool'"))

# A busy reader can outlive its brief affinity window. An unpinned
# anonymous fallback may save a different head (media instead of replies)
# and discard that reader's active walk. Match the live owner and policy,
# never reserve a job for an invalid, parked or cooling continuation.
_ACTIVE_HEAD = sql.SQL("""
    jobs.job_type='timeline' AND jobs.payload->>'source'='fxembed'
    AND NOT jobs.payload ?| ARRAY['profileRoute','recoveryRoute','byHandle','anchorPostId','publicReview',
                                  'privateUid','mark','requiresLogin','loginRequired','reviewParked','sourceRefused']
    AND (jobs.payload->'recent'='true'::jsonb OR jobs.payload->'pool'->'primary'='true'::jsonb)
    AND jobs.payload->'pool'->'paged'='true'::jsonb
    AND jobs.payload->'pool'->>'route' IN ('replies','statuses')
    AND NOT jobs.payload->'pool' ?| ARRAY['listing','standby','failures','issue','outcome','awaitHead']
    AND {valid_ticket}
    AND coalesce({due}<=extract(epoch FROM clock_timestamp()),true)
    AND NOT EXISTS (SELECT FROM source_progress p
        WHERE p.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed')
    AND EXISTS (SELECT FROM targets live
        WHERE live.handle=jobs.payload->>'handle' AND live.source='fxembed' AND live.state='syncing'
        AND live.user_id=jobs.payload->>'anchorUserId' AND live.user_id=jobs.payload->'pool'->>'uid'
        AND coalesce(jobs.payload->>'userId',live.user_id)=live.user_id
        AND coalesce(jobs.payload->>'checkpointOwner',live.user_id)=live.user_id
        AND jobs.payload->'pool'->>'route'={expected})
""").format(valid_ticket=_TICKET, due=sql.SQL(pool_limits.ticket_due("jobs")),
            expected=source_admission.initial_listing_sql("live"))

_CAPACITY = sql.SQL("""NOT EXISTS (SELECT FROM provider_cooldowns
    WHERE provider='fxembed_pool' AND retry_at>clock_timestamp()) AND """ + pool_limits.ticket("jobs", wall=True))


def can_resume(db, job_id):
    """Check again after a head failed between claim and the actual read."""
    live = source_admission.pool_held(sql.SQL("({}) AND {}").format(_ACTIVE_HEAD, _CAPACITY))
    return db.execute(sql.SQL("SELECT FROM jobs WHERE job_id=%s AND {}").format(live), (job_id,)).fetchone() is not None


_HELD = sql.SQL("""(
    jobs.payload->'pool' ? 'next'
    AND {valid_ticket}
    AND ((jobs.job_type='timeline'
           AND coalesce(jobs.payload->>'checkpointOwner'=jobs.payload->'pool'->>'uid',true)
           AND coalesce(jobs.payload->>'profileRoute',
               CASE WHEN jobs.payload->'pool'->>'route'='statuses' THEN 'statuses' ELSE 'replies' END)
               =jobs.payload->'pool'->>'route')
         OR (jobs.job_type='status' AND jobs.payload->>'id'=jobs.payload->'pool'->>'post'
             AND coalesce(jobs.payload->>'ranking','likes')=jobs.payload->'pool'->>'ranking'))
    AND {capacity}
    AND (CASE WHEN jobs.payload->'pool'->>'holdUntil' ~ '^[0-9]{{1,12}}$'
             THEN (jobs.payload->'pool'->>'holdUntil')::bigint>extract(epoch FROM clock_timestamp())
             ELSE false END
         OR ({blocked} AND {active}) IS TRUE))""")


def available():
    # Disabling the rollout must immediately release outstanding article holds.
    # Compute availability once per operation, not once per waiting job.
    blocked = sql.SQL("""jobs.payload->'pool'->>'route' IN (
        SELECT op.name FROM (VALUES ('replies'),('statuses')) AS op(name) WHERE {}
    )""").format(source_admission.direct_blocked(sql.SQL("op.name")))
    held = source_admission.pool_held(_HELD.format(
        capacity=_CAPACITY, active=_ACTIVE_HEAD, valid_ticket=_TICKET,
        blocked=blocked,
    ))
    if not articles_enabled():
        held = sql.SQL("({} AND jobs.payload->>'profileRoute' IS DISTINCT FROM 'articles')").format(held)
    return sql.SQL(" AND NOT {}").format(held)


def filter_articles(db, uid, items):
    """Fill a missing body once, without replacing existing captions or media."""
    by_id = {item["id"]: item for item in items if not item.get("_context")}
    known, removed = set(), set()
    for row in db.execute(
        """SELECT ids.id, p.author_user_id, p.is_stub, v.raw_post,
                  (e.post_id IS NOT NULL OR public_post_locked(ids.id,%s)
                   OR EXISTS (SELECT FROM remote_posts r WHERE r.post_id=ids.id AND r.resolved_at IS NULL)
                   OR EXISTS (SELECT FROM remote_accounts a WHERE a.user_id=%s AND a.resolved_at IS NULL)
                  ) AS denied
           FROM unnest(%s::text[]) ids(id)
           LEFT JOIN exclusions e ON e.post_id=ids.id
           LEFT JOIN posts p ON p.post_id=ids.id
           LEFT JOIN post_versions v ON v.version_id=p.selected_version_id""",
        (uid, uid, list(by_id)),
    ):
        pid = row["id"]
        if row["denied"] or row["author_user_id"] not in (None, uid):
            removed.add(pid)
            known.add(pid)
            continue
        if row["is_stub"] is not False:
            continue
        prior = row["raw_post"] or {}
        if row["author_user_id"] != uid or (prior.get("article") or "").strip():
            known.add(pid)
            continue
        for key in ("text", "media"):
            if prior.get(key):
                by_id[pid][key] = prior[key]
    return list(by_id.values()), known, removed


def defer_page(saved, retry_at):
    """Honor issuer pacing on this exact ticket, never shorten an existing deadline."""
    now = time()
    if saved.get("next") and retry_at and retry_at > now:
        saved["retryAt"] = max(retry_at, saved.get("retryAt", 0))
        if saved["retryAt"] > now + source_schedule.TICKET_GRACE:
            saved.pop("holdUntil", None)


def page(saved):
    if "next" not in saved:
        return None
    return PoolPage(saved["uid"], saved["route"], saved["next"])


def advance(saved, uid, route, items, token, added, budget, *, known_page=False, park_known=False,
            article_sweep=False):
    # Tickets are randomized. Repeated *content* is the reliable cycle signal.
    state = {"uid": uid, "route": route, "paged": True, "added": added}
    if saved.get("profile"):
        state["profile"] = True
    count = state["pages"] = saved.get("pages", 0) + 1
    events = sorted({x.get("eventId") or x["id"] for x in items if not x.get("_context")})
    signature = digest(events)
    prior = saved.get("seen", [])
    repeated = signature in prior if events else saved.get("empty")
    # A fresh, verified article sweep can check one gap on its own ticket.
    # When supplementing another issuer's cursor, hand control straight back.
    overlap = known_page and saved.get("knownPage")
    # A scheduled peer may finish its two-page check before the direct
    # reader even starts. Only park a verified, distinct, unbroken pair.
    park = (overlap and park_known and count == 2 and saved.get("walkData") and events
            and saved.get("uid") == uid and saved.get("route") == route
            and valid_ticket(saved.get("next")) and len(prior) == 1)
    if (
        not valid_ticket(token) or repeated or token == saved.get("next")
        or (overlap and not park)
        or (route == "articles" and (known_page or (not events and not article_sweep)))
    ):
        if repeated or (token and token == saved.get("next")):
            outcome = "replayed"
        elif token is None:
            outcome = "end"
        else:
            outcome = "known" if overlap else "invalid"
        return {**state, "listing": True, "outcome": outcome}
    if "verifyLimit" in saved:
        limit = saved["verifyLimit"]
        if type(limit) is not int or not 1 <= count < limit <= 64:
            return {**state, "listing": True, "outcome": "inconclusive"}
        state["verifyLimit"] = limit
    if known_page:
        state["knownPage"] = True
    state.update(next=token, seen=[*prior[-63:], signature], empty=not events)
    now = int(time())
    if not park:
        source_schedule.ticket_turn(state, now, budget)
    if count == 1 and park_known and events and not saved.get("priorPages"):
        # No standby yet. The other reader may acquire its first page
        # before we have fetched this ticket's continuation.
        state["headUntil"] = now + 300
    if park:
        state.update(standby=True, awaitHead=now + 300)
    return state


def restored_head(previous, current, items, token, terminal):
    """Carry just the first IDs of a richer, unanchored recovery walk.

    Unlike an incremental scan there is no previous boundary to meet. Only
    an explicit end on the same certified chain can replace a fallback head.
    """
    if previous.get("priorPages") or current.get("priorPages"):
        return None
    if current["pages"] == 1:
        head = [x.get("eventId") or x["id"] for x in items if not x.get("_context")][:6]
    elif (previous.get("walkData") and valid_ticket(previous.get("next"))
          and previous.get("uid") == current["uid"] and previous.get("route") == current["route"]
          and previous.get("pages") == current["pages"] - 1):
        head = previous.get("restoreHead")
    else:
        return None
    if not head:
        return None
    if terminal and token is None:
        return head
    if current.get("walkData") and valid_ticket(current.get("next")):
        current["restoreHead"] = head
    return None


def save_terminal_head(previous, saved, items, terminal):
    """A verified first page and an empty final page can arrive before the issuer.

    advance() discards the ticket at a terminal page. Keep the exact event
    digest briefly so ordering alone cannot force another pagination request.
    """
    if not (terminal and not items and previous.get("walkData") and valid_ticket(previous.get("next"))
            and previous.get("uid") == saved["uid"] and previous.get("route") == saved["route"]
            and not previous.get("priorPages")):
        return
    seen = previous.get("seen", [])
    # advance() normally treats two empty pages as a replay. Only a verified
    # walk, with no reuse of either ticket, may bridge a single empty gap.
    direct = (saved.get("pages") == 2 and len(seen) == 1 and not previous.get("empty")
              and saved.get("outcome") == "end")
    gap = (saved.get("pages") == 3 and len(seen) == 2 and previous.get("empty")
           and saved.get("outcome") == "replayed" and seen[1] == digest([])
           and previous.get("gapOrigin") and previous["gapOrigin"] != digest(previous["next"]))
    if (direct or gap) and seen[0] != digest([]):
        saved.update(outcome="end", terminalHead=seen[0], awaitHead=int(time()) + 300)


def confirms_head(saved, uid, route, signature):
    """Only the first page of a fresh pair can corroborate the direct head."""
    if not (signature and saved.get("awaitHead", 0) > time()
            and saved.get("uid") == uid and saved.get("route") == route and saved.get("pages") in (2, 3)):
        return False
    if saved.get("terminalHead"):
        return (saved.get("outcome") == "end" and saved.get("listing") and not saved.get("next")
                and saved["terminalHead"] == signature)
    seen = saved.get("seen", [])
    return (saved["pages"] == 2 and saved.get("standby") and saved.get("walkData") and valid_ticket(saved.get("next"))
            and len(seen) == 2 and seen[0] == signature and seen[1] != signature)


def profile_receipt(job, current):
    """Bind an unchanged, already stored two-page check to a pending profile refresh."""
    p = job["payload"]
    saved = p["pool"]
    route, uid, seen = saved.get("route"), saved.get("uid"), saved.get("seen") or []
    if (not current or current["state"] != "syncing" or current["protected"] or current["has_progress"]
            or current["source"] != "fxembed" or p.get("source") != current["source"]
            or not uid or uid != current["user_id"] or uid != p.get("anchorUserId") or uid != p.get("userId")
            or route != p.get("headRoute") or route not in ("replies", "statuses")
            or not p.get("refreshProfile") or not p.get("recent") or not p.get("anchors")
            or p["anchors"] != current["head_ids"] or p.get("listingHeads", {}).get(route) != p["anchors"]
            or job.get("last_error_code") or job.get("parent_job_id")
            or any(p.get(k) for k in ("profileRoute", "coverageCheck", "coverageReview", "coverageFollowup",
                                      "privateUid", "byHandle", "forceNext", "publicReview", "anchorPostId",
                                      "backlog", "recoveryRoute", "pageHistory"))
            or saved.get("added") != 0 or saved.get("pages") != 2 or not saved.get("knownPage")
            or saved.get("priorPages") or saved.get("failures") or not saved.get("standby")
            or len(seen) != 2 or not confirms_head(saved, uid, route, seen[0])):
        return None
    return digest([job["job_id"], p["scope"], p["handle"], uid, route, p["anchors"],
                   current["capture_policy"], seen, saved["awaitHead"]])


def confirms_between_pages(previous, saved, signature):
    """The issuer matched its anchors between two verified, distinct peer pages."""
    seen = saved.get("seen", [])
    return (signature and previous.get("headUntil", 0) > time() and previous.get("pages") == 1
            and previous.get("uid") == saved["uid"] and previous.get("route") == saved["route"]
            and previous.get("walkData") and previous.get("seen") == [signature]
            and not previous.get("priorPages") and not previous.get("failures")
            and valid_ticket(previous.get("next")) and valid_ticket(saved.get("next"))
            and previous["next"] != saved["next"] and saved["pages"] == 2
            and saved.get("walkData") and not saved.get("empty")
            and len(seen) == 2 and seen[0] == signature and seen[1] != signature)


def replacement_pair(job_id, uid, route, anchors, previous, saved):
    """The first two uninterrupted verified pages are evidence, never completion on their own."""
    head = previous.get("recentHead")
    signatures = saved.get("seen", [])
    missing = previous.get("remaining")
    if (saved.get("pages") != 2 or previous.get("pages") != 1 or not saved.get("knownPage")
            or previous.get("added") != 1 or saved.get("added") != 1
            or previous.get("priorPages") or previous.get("failures") or not previous.get("walkData")
            or not valid_ticket(previous.get("next")) or not valid_ticket(saved.get("next"))
            or previous["next"] == saved["next"] or not saved.get("walkData") or saved.get("empty")
            or previous.get("uid") != uid or previous.get("route") != route
            or head != saved.get("recentHead") or saved.get("remaining") != missing
            or len(signatures) != 2 or signatures[0] == signatures[1]
            or previous.get("seen") != signatures[:1] or not listing_boundary.shifted(anchors, missing, head)):
        return None
    return {"proof": listing_boundary.witness(job_id, uid, route, anchors, head, signatures),
            "until": int(time()) + 300}


def recent_head(previous, current, items, token, anchors, *, matched=False, terminal=False, prior_terminal=None):
    """Require an unbroken walk, all anchors, and a distinct page or corroborated end."""
    events = [r.get("eventId") or r["id"] for r in items if not r.get("_context")]
    if token is not None and (not valid_ticket(token) or token == previous.get("next")):
        return None
    if not previous.get("pages"):
        if not events:
            return None
        head, remaining = events[:6], anchors
    elif (previous.get("recentHead") and previous.get("next")
          and previous.get("uid") == current["uid"] and previous.get("route") == current["route"]):
        # Two known pages can stop advance() too. A replay or an interrupted
        # page may never stand in for that second read, even on a new ticket.
        head, remaining = previous["recentHead"], previous["remaining"]
        if not events:
            if remaining or not previous.get("walkData"):
                return None
            if not matched:
                # The ordered anchors must match. For a page larger than
                # the stored six, require the exact full-page signature of
                # an earlier verified end on this tab. Carry across one gap.
                if head != anchors:
                    return None
                signature = prior_terminal or digest(sorted(anchors))
                if current.get("next"):
                    if previous.get("pages") != 1 or previous.get("seen") != [signature]:
                        return None
                elif not terminal or current.get("terminalHead") != signature:
                    return None
        elif not current.get("next") and digest(sorted(set(events))) in previous.get("seen", []):
            return None
    else:
        return None
    missing = sorted(set(remaining) - set(events))
    if not missing and current["pages"] >= 2 and (events or terminal):
        return head
    if current.get("next"):
        current.update(recentHead=head, remaining=missing)
    return None


def verified_tail(previous, current, items, token, *, article_sweep=False):
    """Certify only one uninterrupted, unfiltered walk from a public listing's head."""
    if previous.get("pages") and ("walkData" not in previous or not previous.get("next")):
        return False
    # walkData belongs to this route only. Added includes other tabs and
    # excludes duplicates, so it cannot distinguish an empty walk.
    rows = any(not item.get("_context") for item in items)
    found = rows or previous.get("walkData", False)
    if current.get("next"):
        current["walkData"] = found
        if not rows and found:
            current["gapOrigin"] = digest(previous["next"])
        return False
    if not found:
        # Only an independent side sweep may end after two clean empty
        # pages. Do not infer anything about the user's main timeline.
        return bool(
            article_sweep and not items and previous.get("empty") is True
            and previous.get("walkData") is False and previous.get("pages") == 1
            and previous.get("route") == current.get("route") == "articles"
            and previous.get("uid") == current.get("uid") and valid_ticket(previous.get("next"))
            and (token is None or (valid_ticket(token) and token != previous["next"]))
        )
    if rows and token is None:
        # A replay remains a replay if the response drops its next ticket.
        events = {row.get("eventId") or row["id"] for row in items if not row.get("_context")}
        return digest(sorted(events)) not in previous.get("seen", [])
    # As with the direct listing, allow a single gap. A replayed page or
    # ticket is not an end, even when the second response was empty.
    return token is None or (
        not rows and previous.get("empty") is True and valid_ticket(token)
        and valid_ticket(previous.get("next")) and token != previous.get("next")
        and bool(previous.get("gapOrigin")) and digest(token) != previous["gapOrigin"]
    )


def checkpoint_coverage(payload, previous, current, items, token, *, first_page, ends):
    """Prove overlap with this exact issuer checkpoint, never convert its cursor."""
    history = payload.get("pageHistory")
    if not history:
        return None
    # A partial, interrupted or pre-upgrade walk cannot certify even a
    # plausible last page. verified_tail carries continuity across empty gaps.
    if previous.get("pages") and not (previous.get("next") and "walkData" in previous):
        return None
    terminal = verified_tail(previous, current, items, token)
    route = current["route"]
    head = payload.get("listingHeads", {}).get(route)
    if (first_page and head and route == payload.get("headRoute")
            and payload.get("recent") and payload.get("matchedAnchors") and payload.get("anchors") == []):
        # The previous head was already reached by the issuer. Require a
        # second, distinct page here too. Never move the live account head
        # on behalf of a detached job.
        if previous.get("pages") and previous.get("matchedHead") != head:
            return None
        if recent_head(previous, current, items, token, head, matched=True, terminal=terminal):
            return "recent_scan"
        if current.get("recentHead"):
            current["matchedHead"] = head
    # A new post can shift every page boundary. The indexed time lookup
    # only identifies candidates. Require the exact two distinct event IDs,
    # never just an overlapping date range or a count of duplicate posts.
    events = {r.get("eventId") or r["id"] for r in items if not r.get("_context")}
    boundaries = False
    if ends and len(set(ends)) == 2:
        witness = [history[-1], *ends]
        if not previous.get("pages") or previous.get("checkpoint") == witness:
            remaining = set(previous.get("missingEnds", ends)) - events
            boundaries = not remaining
            if current.get("next"):
                current.update(checkpoint=witness, missingEnds=sorted(remaining))
    if not terminal or not previous.get("pages"):
        return None
    if boundaries or history[-1] in previous.get("seen", ()) or (events and history[-1] == digest(sorted(events))):
        return "endpoint_exhausted"
    return None


def conversation_page(saved, post, ranking):
    if saved.get("post") == post and saved.get("ranking") == ranking and valid_ticket(saved.get("next")):
        return PoolPage(post, ranking, saved["next"])
    return None


def conversation_checkpoint(previous, post, ranking, ticket, traversed, added):
    # Keep only pool-owned state here. source_progress.cursor belongs to
    # the anonymous reader even while the pool covers overlapping pages.
    saved = {"status": True, "paged": True, "pages": previous.get("pages", 0) + 1,
             "added": previous.get("added", 0) + added}
    if ticket:
        saved.update(post=post, ranking=ranking, next=ticket, traversed=sorted(traversed))
        source_schedule.ticket_turn(saved, int(time()))
    return saved


def interrupted(saved, stage, transient, limited):
    state = dict(saved)
    state.pop("holdUntil", None)
    # A provider or target deadline is enforced by the shared claim. No
    # page was read, so retain the exact ticket or an unattempted first page.
    if limited:
        return state
    if stage in ("listing", "status"):
        state["paged"] = True
    if state.get("next") and transient:
        n = state.get("failures", 0)
        if n < 3:
            state["failures"] = n + 1
            state["retryAt"] = int(time()) + (30, 120, 600)[n]
            return state
    for key in ("next", "retryAt", "seen", "empty", "traversed"):
        state.pop(key, None)
    if stage == "listing":
        state["outcome"] = "interrupted"
    return {**state, stage: True}

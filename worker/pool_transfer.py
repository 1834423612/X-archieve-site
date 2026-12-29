"""Keep only the authenticated list's own opaque checkpoint and short-lived priority."""

from time import time

from psycopg import sql

from .ingest import digest
from .pool_client import PoolPage, valid_ticket

# The row lease fences writers during I/O. Between pages give the new owner
# priority only while it can actually work, even if the previous host recovers.
AVAILABLE = sql.SQL(""" AND NOT (
    jobs.job_type='timeline' AND jobs.payload->'pool' ? 'next'
    AND coalesce(jobs.payload->>'profileRoute','replies')=jobs.payload->'pool'->>'route'
    AND CASE WHEN jobs.payload->'pool'->>'holdUntil' ~ '^[0-9]{1,12}$'
             THEN (jobs.payload->'pool'->>'holdUntil')::bigint>extract(epoch FROM clock_timestamp())
             ELSE false END
    AND NOT EXISTS (SELECT FROM provider_cooldowns
                     WHERE provider='fxembed_pool' AND retry_at>clock_timestamp()))""")


def page(saved):
    if "next" not in saved:
        return None
    return PoolPage(saved["uid"], saved["route"], saved["next"])


def advance(saved, uid, route, items, token, added, budget, *, known_page=False):
    # Tickets are randomized. Repeated *content* is the reliable cycle signal.
    state = {"uid": uid, "route": route, "paged": True, "added": added}
    if saved.get("profile"):
        state["profile"] = True
    count = state["pages"] = saved.get("pages", 0) + 1
    events = sorted({x.get("eventId") or x["id"] for x in items if not x.get("_context")})
    signature = digest(events)
    prior = saved.get("seen", [])
    repeated = signature in prior if events else saved.get("empty")
    # A pinned item or one empty/filtered page is not a stopping signal.
    # Only an incremental supplement may end on consecutive known pages.
    if not valid_ticket(token) or repeated or token == saved.get("next") or (known_page and saved.get("knownPage")):
        return {**state, "listing": True}
    if known_page:
        state["knownPage"] = True
    state.update(next=token, seen=[*prior[-63:], signature], empty=not events)
    now = int(time())
    if count % budget == 0:
        state["retryAt"] = now + 300
    else:
        state["holdUntil"] = now + 90
    return state


def interrupted(saved, stage, transient, limited):
    state = dict(saved)
    state.pop("holdUntil", None)
    if stage == "listing":
        state["paged"] = True
    if state.get("next") and (transient or limited):
        # The pool can retry only its own page, independently of the original
        # deadline. Cooldowns from the server remain a separate mandatory gate.
        n = state.get("failures", 0)
        if limited or n < 3:
            state["failures"] = n + int(not limited)
            state["retryAt"] = int(time()) + (1 if limited else (30, 120, 600)[n])
            return state
    for key in ("next", "retryAt", "seen", "empty"):
        state.pop(key, None)
    return {**state, stage: True}

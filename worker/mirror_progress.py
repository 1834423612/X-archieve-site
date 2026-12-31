"""Independent anonymous checkpoints for public jobs. No credentials or official cursors."""

from psycopg import sql
from psycopg.types.json import Jsonb

from .ingest import digest
from .sources import secondary_origin

# Mirror claims and ordinary claims share the same account fence and job row.
# A timeline supplement is not an attempt on the official checkpoint. An exact
# public post, on the other hand, is a complete request with its normal budget.
CANDIDATES = sql.SQL("""jobs.job_type IN ('timeline','status') AND payload->>'source'='fxembed'
    AND jobs.state='ready' AND NOT payload ?| ARRAY['anchorPostId','privateUid','mark','loginRequired','requiresLogin']
    AND (jobs.last_error_code IS NULL OR jobs.last_error_code ~ '^http_5[0-9]{2}$'
        OR (jobs.last_error_code='http_429' AND jobs.attempts>0 AND jobs.run_after<=now())
        OR jobs.last_error_code IN ('route_cooling','http_408','page_budget','invalid_response','source_check',
           'ReadTimeoutError','TimeoutError','ConnectTimeoutError','ConnectionResetError',
           'ConnectionError','NewConnectionError','NameResolutionError','ProtocolError','URLError'))""")

PINNED = sql.SQL("""(jobs.job_type='status' AND jobs.payload->>'source'='fxembed'
    AND jobs.payload->>'replyCheck' IS DISTINCT FROM 'root'
    AND jobs.payload->>'mirrorCursor'='true' AND EXISTS (SELECT FROM source_progress sp
        WHERE sp.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
        AND sp.cursor IS NOT NULL))""")

AVAILABLE = sql.SQL(""" AND (NOT EXISTS (SELECT FROM public_target_holds WHERE retry_at>now())
    OR public_hold_until(jobs.payload) IS NULL)""")

JOINS_TEMPLATE = sql.SQL(""" LEFT JOIN targets mt ON jobs.job_type='timeline' AND mt.handle=jobs.payload->>'handle'
    LEFT JOIN source_progress cp ON cp.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
    CROSS JOIN LATERAL (SELECT CASE WHEN jobs.payload->>'profileRoute' IN ('media','articles')
        THEN jobs.payload->>'profileRoute' ELSE 'statuses' END AS variant) list
    LEFT JOIN public_mirror_progress mp ON mp.user_id=mt.user_id AND mp.route=list.variant
    CROSS JOIN LATERAL (SELECT (mp.page IS NOT NULL AND mp.checked_at>now()-interval '24 hours') AS paging,
         EXISTS (SELECT FROM timeline_health h WHERE h.source={series}
                AND h.route=jobs.payload->>'profileRoute' AND h.pagination=(cp.cursor IS NOT NULL)
                AND h.retry_at>now())
         OR EXISTS (SELECT FROM provider_cooldowns WHERE provider={issuer} AND retry_at>now())
         OR (jobs.run_after>now() AND jobs.last_error_code IS NOT NULL) AS blocked) avail""")

# Don't convert a primary's local 5xx backoff into a wait for a different
# endpoint. Explicit server waits are enforced separately by AVAILABLE.
ELIGIBLE = sql.SQL(""" AND (
    (jobs.job_type='status' AND jobs.run_after<=now() AND (cp.cursor IS NULL OR jobs.payload->>'mirrorCursor'='true')
     AND NOT EXISTS (SELECT FROM exclusions e WHERE e.post_id=jobs.payload->>'id')
     AND NOT public_post_locked(jobs.payload->>'id',public_job_owner(jobs.payload))
     AND NOT EXISTS (SELECT FROM protected_authors a
          WHERE a.user_id=(SELECT author_user_id FROM posts WHERE post_id=jobs.payload->>'id')))
    OR (jobs.job_type='timeline'
        AND (jobs.run_after<=now() OR jobs.last_error_code ~ '^http_5[0-9]{2}$'
             OR jobs.last_error_code IN ('route_cooling','http_408','ReadTimeoutError','TimeoutError',
                                         'ConnectTimeoutError','ProtocolError','NewConnectionError'))
        AND mt.state IN ('syncing','waiting','ready') AND mt.source='fxembed'
        AND coalesce(jobs.payload->>'anchorUserId',jobs.payload->>'userId',mt.user_id) IS NOT DISTINCT FROM mt.user_id
        AND NOT EXISTS (SELECT FROM protected_authors a WHERE a.user_id=mt.user_id OR a.handle=mt.handle)
        AND ((mt.user_id IS NULL AND (NOT jobs.payload ? 'mirror' OR jobs.last_error_code='source_check'))
            OR (mt.user_id IS NOT NULL
                AND (mp.retry_at IS NULL OR mp.retry_at<=now())
                AND (avail.blocked OR jobs.last_error_code='source_check' OR (NOT avail.paging AND
                     (jobs.payload->'mirror'->>'state' IS DISTINCT FROM 'profile' OR jobs.attempts>0 OR cp.pages>0))
                     OR (jobs.payload->>'profileRoute'='replies' AND cp.cursor IS NOT NULL
                         AND cp.updated_at>mp.checked_at))
                AND NOT EXISTS (SELECT FROM timeline_health h WHERE h.source='mirror'
                    AND h.retry_at>now() AND h.pagination=avail.paging AND h.route=list.variant))))
    )""")

# Rotate across accounts, including active continuations and fresh heads.
RANK = sql.SQL("""CASE WHEN jobs.job_type='timeline' AND mt.user_id IS NULL THEN 0
                       WHEN avail.blocked THEN 1 ELSE 2 END, mp.checked_at NULLS FIRST,""")


def hold(db, payload, provider):
    if payload.get("source") != "fxembed":
        return
    targets = [
        prefix + value
        for prefix, value in (
            ("post:", payload.get("id")),
            ("handle:", payload.get("handle") or payload.get("replyHandle")),
            ("uid:", db.execute("SELECT public_job_owner(%s) AS uid", (Jsonb(payload),)).fetchone()["uid"]),
        )
        if value
    ]
    db.execute(
        """INSERT INTO public_target_holds(target,provider,retry_at)
           SELECT name,provider,retry_at FROM provider_cooldowns CROSS JOIN unnest(%s::text[]) name
           WHERE provider=%s AND retry_at>clock_timestamp()
           ON CONFLICT(target,provider) DO UPDATE SET retry_at=greatest(public_target_holds.retry_at,excluded.retry_at)""",
        (targets, provider),
    )


def post_stop_reason(payload):
    if payload.get("replyQueue") or payload.get("replyRechecks") or payload.get("checkpointOwner"):
        return "reply_scope_changed"
    return "post_protected"


def post_access(db, payload):
    # Recheck before I/O and again under the writer fence. Return the
    # pending cursor so the lease and progress reads can travel with it.
    return db.execute(
        """SELECT CASE WHEN %s THEN public_post_locked(%s,public_job_owner(%s))
                       ELSE false END AS locked,
                  EXISTS (SELECT FROM exclusions WHERE post_id=%s) AS excluded""",
        (payload.get("source") == "fxembed", payload["id"], Jsonb(payload), payload["id"]),
    )


def private_post(db, payload):
    return payload.get("source") == "fxembed" and post_access(db, payload).fetchone()["locked"]


def checkpoint(db, uid, route):
    return (
        db.execute(
            """SELECT head,failures,idle_rounds,
                  CASE WHEN checked_at>now()-interval '24 hours' THEN page END AS page
           FROM public_mirror_progress WHERE user_id=%s AND route=%s""",
            (uid, route),
        ).fetchone()
        or {}
    )


def advance(previous, uid, route, items, token, added, head):
    """Use prior complete head anchors to bound later incremental scans."""
    ids = list(dict.fromkeys(i["id"] for i in items if not i.get("_context")))
    if not token or route not in ("statuses", "media"):
        return None
    pages = previous.get("pages", [])
    cursors = previous.get("cursors", [])
    signature = digest(sorted(ids))
    if digest(token) in cursors or (signature in pages if ids else previous.get("empty")):
        return None
    hits = set(previous.get("hits", [])) | (set(ids) & set(head))
    if len(hits) >= 2:  # A lone pin is not an incremental boundary.
        return None
    return {
        "issuer": digest([secondary_origin(), "id:" + uid, route]),
        "token": token,
        "pages": [*pages[-127:], signature],
        "cursors": [*cursors[-127:], digest(token)],
        "count": previous.get("count", len(pages)) + 1,
        "added": added,
        "head": previous.get("head") or ids[:6],
        "empty": not ids,
        "hits": sorted(hits),
    }


def save(db, uid, route, saved, items, token, added, *, retry, limited):
    previous = saved.get("page") or {}
    head = saved.get("head", [])
    failures = saved.get("failures", 0)
    idle = saved.get("idle_rounds", 0)
    if limited:
        # A provider wait says nothing about whether the cursor is valid.
        page, delay = previous or None, limited
    elif retry:
        # Keep the exact token for a transient interruption. Recheck the
        # issuing host, author and list again before every dispatch.
        # A cursor that fails repeatedly may itself be invalid. Leave the
        # primary untouched and restart only the anonymous list after backoff.
        page = (previous or None) if failures < 2 else None
        failures = min(5, failures + 1)
        delay = (60, 300, 900, 1800, 3600)[failures - 1]
    elif items is None:
        page, failures, delay = None, 0, 86400
    else:
        failures = 0
        page = advance(previous, uid, route, items, token, added, head)
        if page:
            # RANK rotates by checked_at on *every* commit. Only an actual
            # error or provider limit needs a future eligibility time.
            delay = 0
        else:
            idle = 0 if added else min(5, idle + 1)
            delay = min(86400, 3600 * 2**idle)
            head = previous.get("head") or [i["id"] for i in items if not i.get("_context")][:6] or head
    db.execute(
        """INSERT INTO public_mirror_progress(user_id,route,retry_at,page,head,failures,idle_rounds)
           -- Immediate pages must remain claimable within this transaction.
           VALUES (%s,%s,CASE WHEN %s=0 THEN now() ELSE clock_timestamp()+make_interval(secs=>%s) END,
                   %s,%s,%s,%s)
           ON CONFLICT(user_id,route) DO UPDATE SET checked_at=clock_timestamp(),
             retry_at=excluded.retry_at, page=excluded.page,head=excluded.head,
             failures=excluded.failures,idle_rounds=excluded.idle_rounds""",
        (uid, route, delay, delay, Jsonb(page) if page else None, head, failures, idle),
    )

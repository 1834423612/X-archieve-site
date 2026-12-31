"""Private collection controls. Never fetch a URL supplied by the client."""

import os
import re
import uuid
from datetime import datetime
from urllib.parse import urlsplit

from psycopg import sql
from psycopg.types.json import Jsonb

from . import (
    media_queue,
    pending,
    pool_client,
    pool_limits,
    private_targets,
    public_sources,
    queue_metrics,
    retry_scope,
    source_admission,
    source_diagnostics,
    source_registry,
    source_schedule,
    sources,
)
from .ingest import FIRST_CAPTURE, guard, handle, queue

HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
RESERVED = {
    "i",
    "home",
    "notifications",
    "settings",
    "messages",
    "search",
    "explore",
    "intent",
    "compose",
    "login",
    "share",
    "logout",
    "signup",
    "lists",
    "bookmarks",
    "communities",
    "hashtag",
    "privacy",
    "tos",
    "account",
    "sessions",
    "direct_messages",
    "chat",
    "jobs",
    "premium",
    "subscriptions",
    "download",
    "widgets",
    "status",
    "statuses",
}
STATES = {
    "active": ["ready", "leased"],
    "paused": ["paused", "dead_letter"],
    "partial": ["partial"],
    "done": ["succeeded"],
}
PAGE_SIZE = 30


def parse_item(value):
    if not isinstance(value, str) or len(value) > 2048:
        raise ValueError("请提供帖子链接或用户名。")
    value = value.strip()
    if re.fullmatch(r"@?[A-Za-z0-9_]{1,15}", value):
        return "handle", handle(value.removeprefix("@")).lower()
    # urlsplit silently removes some control characters. Reject ambiguous input
    # first, then inspect only the authority and path, never the share parameters.
    if re.search(r"[\s\x00-\x1f\x7f\\]", value):
        raise ValueError("链接中不能包含空格、反斜杠或控制字符。")
    if re.match(r"[A-Za-z0-9.]+/", value):
        value = "https://" + value
    url = urlsplit(value)
    if url.scheme == "https" and url.netloc.lower() in HOSTS:
        post = re.fullmatch(
            r"/([A-Za-z0-9_]{1,15}|i/web)/status(?:es)?/([1-9][0-9]{0,31})(?:/(?:photo|video)/[1-4])?/?",
            url.path,
        )
        if post and (post[1].lower() not in RESERVED or post[1] == "i"):
            return "status", post[2]
        profile = re.fullmatch(
            r"/@?([A-Za-z0-9_]{1,15})(?:/(?:with_replies|reposts|media|articles|highlights|photo|header_photo))?/?",
            url.path,
        )
        if profile and profile[1].lower() not in RESERVED:
            return "handle", profile[1].lower()
    raise ValueError("请使用有效的 X 帖子链接、主页链接或 @用户名。")


def status_hint(value):
    """Display hint from an already parsed status URL. Never used to bind an ID."""
    url = urlsplit(value.strip() if "://" in value else "https://" + value.strip())
    first = url.path.split("/")[1].lower()
    return first if first not in RESERVED else None


def parse_batch(text):
    if not isinstance(text, str) or not text.strip() or len(text) > 102400:
        raise ValueError("请输入帖子链接或账号，每行一项。")
    items = []
    for index, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        if len(items) >= 50:
            raise ValueError("每批最多 50 项。")
        try:
            items.append(parse_item(line))
        except ValueError:
            raise ValueError(f"第 {index} 行格式有误，请检查链接或用户名。整批尚未提交。") from None
    return items


def interval():
    return source_schedule.page_interval()


def _tracked_aliases(db, handles):
    """Only the latest known handle of a bound UID can alias a target."""
    if not handles:
        return set()
    return {
        row["alias"]
        for row in db.execute(
            """SELECT lower(current_name.handle) AS alias FROM targets t
               JOIN LATERAL (
                   SELECT handle FROM user_snapshots WHERE user_id=t.user_id AND handle IS NOT NULL
                   ORDER BY snapshot_id DESC LIMIT 1
               ) current_name ON true
               WHERE t.user_id IS NOT NULL AND lower(current_name.handle)=ANY(%s)
                 AND lower(current_name.handle)<>t.handle""",
            (handles,),
        )
    }


def _new_target(db, name, policy, anchor=None):
    """Publish a target and its first head atomically, without a scheduler pass."""
    scope = uuid.uuid4().hex
    payload = {
        "source": "fxembed", "scope": scope, "handle": name,
        "recent": False, "anchors": [], "userId": None,
    }
    if anchor:
        payload["anchorPostId"] = anchor
    return db.execute(
        """WITH added AS (
               INSERT INTO targets(handle,source,state,capture_policy)
               VALUES (%s,'fxembed','syncing',%s)
               ON CONFLICT DO NOTHING RETURNING handle
           )
           INSERT INTO jobs(job_type,dedupe_key,payload,priority)
           SELECT 'timeline',%s,%s,%s FROM added RETURNING job_id""",
        (name, Jsonb(policy), scope, Jsonb(payload), FIRST_CAPTURE),
    )


def enqueue(db, items, *, refresh=False, policies=None):
    if type(refresh) is not bool or (refresh and (len(items) != 1 or items[0][0] != "status")):
        raise ValueError("更新快照只适用于一条帖子。")
    # Serialize the lookup with other submitters and reply_queue.dispatch().
    # A new UUID is a scan identifier, never the identity of an input.
    guard(db)
    summary = {"queued": 0, "added": 0, "duplicates": 0, "excluded": 0}
    aliases = _tracked_aliases(db, [v.lower() for k, v in items if k == "handle"])
    ids = [value for kind, value in items if kind == "status"]
    blocked, duplicates = set(), set()
    if ids:
        blocked = {
            r["post_id"]
            for r in db.execute(
                """SELECT post_id FROM exclusions WHERE post_id=ANY(%s)
                   UNION ALL SELECT post_id FROM remote_posts WHERE post_id=ANY(%s)
                   AND resolved_at IS NULL AND (NOT %s OR reason<>'unavailable')""",
                (ids, ids, refresh),
            )
        }
        # A timeline item or a bookmark enrichment alone does not establish that
        # the user requested a conversation. A released exclusion leaves a stub.
        duplicates = {
            r["id"]
            for r in db.execute(
                """SELECT DISTINCT j.payload->>'id' AS id FROM jobs j
                   LEFT JOIN posts p ON p.post_id=j.payload->>'id'
                   WHERE j.job_type='status' AND j.payload->>'id'=ANY(%s) AND (
                       (j.state<>'succeeded' AND NOT (
                           j.payload ? 'replyQueue' AND j.state IN ('paused','dead_letter')
                           AND j.last_error_code IS DISTINCT FROM 'manual_pause'))
                       OR (j.state='succeeded' AND NOT %s AND p.is_stub IS NOT TRUE
                           AND NOT j.payload ? 'mark' AND NOT starts_with(j.dedupe_key,'enrich:'))
                   )""",
                (ids, refresh),
            )
        }
    # Pipeline writes in input order. Provider admission enforces each rate limit.
    heads = []
    with db.pipeline():
        for kind, value in items:
            policy = (policies or {}).get((kind, value), {})
            if kind == "handle":
                value = value.lower()
                if value in aliases:
                    summary["duplicates"] += 1
                    continue
                heads.append(_new_target(db, value, policy))
            elif value in blocked:
                summary["excluded"] += 1
            elif value in duplicates:
                summary["duplicates"] += 1
            else:
                scope = uuid.uuid4().hex
                payload = {"id": value, "source": "fxembed", "scope": scope}
                if refresh:
                    payload["manualSnapshot"] = True
                if policy:
                    payload["capturePolicy"] = policy
                queue(db, "status", scope, payload, priority=100 if refresh else FIRST_CAPTURE)
                duplicates.add(value)
                summary["queued"] += 1
    for head in heads:
        summary["added" if head.fetchone() else "duplicates"] += 1
    return summary


def enqueue_anchor(db, items, pid, *, policies=None):
    """Use a public post ID only as a hint. The worker verifies the actual author."""
    if (
        len(items) != 1
        or items[0][0] != "handle"
        or not isinstance(pid, str)
        or not re.fullmatch(r"[1-9][0-9]{0,31}", pid)
    ):
        raise ValueError("请提供单个作者和该作者的公开帖子 ID。")
    _, name = items[0]
    guard(db)
    result = {"queued": 0, "added": 0, "duplicates": 0, "excluded": 0}
    if db.execute("""SELECT 1 FROM exclusions WHERE post_id=%s UNION ALL
                  SELECT 1 FROM remote_posts WHERE post_id=%s AND resolved_at IS NULL""", (pid, pid)).fetchone():
        result["excluded"] = 1
        return result
    if name in _tracked_aliases(db, [name]):
        result["duplicates"] = 1
        return result
    if _new_target(db, name, (policies or {}).get(items[0], {}), pid).fetchone():
        result["added"] = 1
        return result
    target = db.execute("SELECT state,source FROM targets WHERE handle=%s FOR UPDATE", (name,)).fetchone()
    if target["source"] != "fxembed" or target["state"] in ("disabled", "waiting"):
        result["duplicates"] = 1
        return result
    if target["state"] == "syncing":
        # Accept a hint only before the first lease. A competing claimant
        # wins immediately; never change a running or previously tried job.
        attached = db.execute(
            """UPDATE jobs SET payload=payload||%s,updated_at=now()
               WHERE job_id=(
                   SELECT job_id FROM jobs WHERE job_type='timeline'
                     AND payload->>'handle'=%s AND payload->>'source'='fxembed'
                     AND state='ready' AND priority=%s AND lease_token=0
                     AND attempts=0 AND last_error_code IS NULL
                     AND NOT payload ?| ARRAY['anchorPostId','anchorUserId','backlog']
                   ORDER BY job_id DESC LIMIT 1 FOR UPDATE SKIP LOCKED
               ) RETURNING job_id""",
            (Jsonb({"anchorPostId": pid}), name, FIRST_CAPTURE),
        ).fetchone()
        result["queued" if attached else "duplicates"] = 1
        return result
    if target["state"] in ("paused", "dead_letter"):
        # Reuse only a failed initial lookup. Never discard a checkpoint, manual
        # pause or cooldown by scheduling another task for the same account.
        old = db.execute(
            """SELECT j.job_id FROM jobs j
          LEFT JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
          WHERE j.job_type='timeline' AND j.payload->>'handle'=%s AND j.payload->>'source'='fxembed'
            AND (j.payload->>'backlog') IS DISTINCT FROM 'true'
            AND j.state IN ('paused','dead_letter') AND coalesce(p.pages,0)=0
            AND j.last_error_code IN ('http_404','http_500','http_502','http_503','http_504','SourceError',
                'profile_mismatch','profile_unconfirmed','profile_suspended','anchor_mismatch','timeline_owner_mismatch',
                'status_unavailable','invalid_response','invalid_cursor','missing_replies','source_unavailable')
          ORDER BY j.job_id DESC LIMIT 1 FOR UPDATE OF j""",
            (name,),
        ).fetchone()
        if not old:
            result["duplicates"] = 1
            return result
        db.execute(
            """UPDATE jobs SET payload=(payload-'anchorUserId') || %s,state='ready',run_after=now(),
                last_error_code=NULL,attempts=0,priority=100,updated_at=now() WHERE job_id=%s""",
            (
                Jsonb({"anchorPostId": pid, "recent": False, "anchors": []}),
                old["job_id"],
            ),
        )
    else:
        scope = uuid.uuid4().hex
        queue(
            db,
            "timeline",
            scope,
            {
                "source": "fxembed",
                "scope": scope,
                "handle": name,
                "recent": False,
                "anchors": [],
                "anchorPostId": pid,
            },
        )
    db.execute("UPDATE targets SET state='syncing' WHERE handle=%s", (name,))
    result["queued"] = 1
    return result


def pause_job(db, jid):
    guard(db)
    # Removing the lease invalidates the worker's fence even if a request is in flight.
    row = db.execute(
        """UPDATE jobs SET state='paused',lease_owner=NULL,lease_until=NULL,
          last_error_code='manual_pause',updated_at=now()
          WHERE job_id=%s AND state IN ('ready','leased') AND job_type IN ('status','window','timeline')
          RETURNING job_type,payload""",
        (jid,),
    ).fetchone()
    if row and row["job_type"] == "timeline" and not row["payload"].get("backlog"):
        db.execute("UPDATE targets SET state='disabled' WHERE handle=%s", (row["payload"]["handle"],))
    return bool(row)


def retry_job(db, jid):
    guard(db)
    row = db.execute(
        sql.SQL("""UPDATE jobs SET state='ready',attempts=0,updated_at=now(),
             priority=CASE WHEN priority=%s AND job_type IN ('timeline','status') THEN 100 ELSE priority END,
             payload={payload}-'checkpointOwner'-'publicReview'-'publicHandoff',
             run_after=CASE WHEN last_error_code IN ('http_429','manual_pause') THEN greatest(run_after,now())
                           ELSE now() END,
             last_error_code=CASE WHEN last_error_code IN ('manual_pause','sources_forbidden','sources_missing','reply_scope_changed')
                                  THEN NULL ELSE last_error_code END
          WHERE job_id=%s AND state IN ('paused','dead_letter')
          AND NOT EXISTS (SELECT FROM jobs j WHERE j.job_id=jobs.job_id AND ({terminal}))
          AND last_error_code IS DISTINCT FROM 'merged_sweep'
          AND (last_error_code IS NULL OR last_error_code NOT IN ('profile_suspended','profile_suspected')
              OR NOT EXISTS (SELECT FROM targets WHERE handle=jobs.payload->>'handle'
                    AND (state='disabled' OR user_id IS DISTINCT FROM public_job_owner(jobs.payload))))
          AND NOT (job_type='status' AND payload->>'source'='fxembed'
                   AND public_post_locked(payload->>'id',public_job_owner(payload)))
          AND (last_error_code IS DISTINCT FROM 'reply_scope_changed' OR NOT jobs.payload ? 'replyQueue'
               OR EXISTS (SELECT FROM public_reply_targets rp JOIN posts p USING(post_id)
                   WHERE rp.post_id=jobs.payload->>'id' AND rp.user_id=jobs.payload->>'userId'
                     AND rp.handle=jobs.payload->>'replyHandle' AND p.availability IN ('available','unknown')))
          AND (coalesce(last_error_code,'') NOT IN ('sources_forbidden','sources_missing') OR (
              NOT EXISTS (SELECT FROM private_fx_runs r WHERE r.job_id=jobs.job_id
                          AND r.state IN ('queued','running','waiting','retry'))
              AND NOT EXISTS (SELECT FROM private_fx_progress p WHERE p.job_id=jobs.job_id)
              AND NOT EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=jobs.payload->>'id')
              AND NOT EXISTS (SELECT FROM targets t WHERE t.state='disabled'
                          AND (t.handle=jobs.payload->>'handle' OR t.user_id=public_job_owner(jobs.payload)))))
          AND NOT EXISTS (
              SELECT FROM jobs active WHERE active.state IN ('ready','leased')
                AND active.job_type=jobs.job_type AND (
                  (jobs.job_type='status' AND active.payload->>'id'=jobs.payload->>'id')
                  OR (jobs.job_type='timeline' AND jobs.payload ? 'recoveryRoute'
                      AND active.payload->>'anchorUserId'=jobs.payload->>'anchorUserId'
                      AND active.payload->>'recoveryRoute'=jobs.payload->>'recoveryRoute'
                      AND coalesce(active.payload->>'byHandle','false')=coalesce(jobs.payload->>'byHandle','false')
                      AND active.payload->>'handle'=jobs.payload->>'handle'
                      AND active.payload->>'source'=jobs.payload->>'source'
                      AND NOT EXISTS (SELECT FROM source_progress s
                          WHERE s.scope IN (coalesce(active.payload->>'scope',active.job_id::text)||':fxembed',
                                            coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed')))))
          AND NOT (job_type='status' AND EXISTS (SELECT FROM exclusions e WHERE e.post_id=jobs.payload->>'id'))
          RETURNING job_type,payload""").format(
            terminal=sql.SQL(pending.TERMINAL),
            payload=retry_scope.retry_payload(sql.SQL("jobs.payload"), job_id=sql.SQL("jobs.job_id"))
        ),
        (FIRST_CAPTURE, jid),
    ).fetchone()
    if row and row["job_type"] == "timeline" and not row["payload"].get("backlog"):
        db.execute("UPDATE targets SET state='syncing' WHERE handle=%s", (row["payload"]["handle"],))
    return bool(row)


def control_target(db, name, action):
    guard(db)
    target = db.execute("SELECT state FROM targets WHERE handle=%s FOR UPDATE", (name,)).fetchone()
    if not target:
        return False
    if action == "sync" and target["state"] in ("ready", "waiting"):
        db.execute("UPDATE targets SET state='ready',next_sync=now() WHERE handle=%s", (name,))
        return True
    if action == "pause" and target["state"] in ("ready", "waiting", "syncing"):
        db.execute("UPDATE targets SET state='disabled' WHERE handle=%s", (name,))
        # Revoke leases on both the head and any historical continuation. Resume
        # only the head here; backlog checkpoints remain available for manual retry.
        db.execute(
            """UPDATE jobs SET state='paused',lease_owner=NULL,lease_until=NULL,
               last_error_code='manual_pause',updated_at=now()
               WHERE state IN ('ready','leased') AND (
                   (job_type='timeline' AND payload->>'handle'=%s) OR
                   (job_type='status' AND payload ? 'replyQueue' AND payload->>'replyHandle'=%s))""",
            (name, name),
        )
        return True
    if action == "resume" and target["state"] == "disabled":
        if db.execute("""SELECT 1 FROM targets t JOIN remote_accounts r ON r.user_id=t.user_id
                         WHERE t.handle=%s AND r.reason='suspended' AND r.resolved_at IS NULL""",
                      (name,)).fetchone():
            return False
        job = db.execute(
            """SELECT job_id FROM jobs WHERE job_type='timeline' AND payload->>'handle'=%s
                 AND (payload->>'backlog') IS DISTINCT FROM 'true' AND state='paused'
                 AND last_error_code='manual_pause' ORDER BY job_id DESC LIMIT 1""",
            (name,),
        ).fetchone()
        if job:
            return retry_job(db, job["job_id"])
        db.execute("UPDATE targets SET state='ready',next_sync=now() WHERE handle=%s", (name,))
        return True
    return False


def timestamps(rows):
    return [{k: v.isoformat() if isinstance(v, datetime) else v for k, v in row.items()} for row in rows]


def attach_author(row, requested_handle):
    """Never treat a pending post ID or a recycled handle as a verified user ID."""
    uid = row.pop("author_id")
    name = row.pop("author_name")
    handle = row.pop("author_handle") or requested_handle
    avatar = row.pop("author_avatar")
    profile = row.pop("author_profile", None)
    protected = row.pop("author_protected", False)
    row["author"] = (
        {
            "id": uid,
            "handle": handle,
            "name": name or ("@" + handle if handle else uid),
            "avatar": avatar,
            **({"profile": profile} if profile else {}),
            **({"protected": True} if protected else {}),
        }
        if uid or handle
        else None
    )


def targets(db, *, include_history=False, owner=None, preview=False):
    # A profile needs its own control only. Prefer the stable UID; match a
    # handle only while a target is unresolved, never across a reassignment.
    where = ""
    params = [include_history]
    if owner is not None:
        where = """WHERE t.user_id=%s OR (t.user_id IS NULL AND t.handle=(
            SELECT lower(handle) FROM current_authors WHERE id=%s))"""
        params.extend((owner, owner))
    rows = db.execute(
        """SELECT t.handle,t.source,t.state,t.capture_policy AS "capturePolicy",t.last_success AS "lastSuccess",
                  CASE WHEN t.capture_policy->>'scheduled' IS DISTINCT FROM 'false' THEN t.next_sync END AS "nextSync",
                  coalesce(cardinality(t.head_ids)>0,false) AS "headSaved",
                  coalesce(history.n,0) AS "historyJobs",
                  coalesce(history.pool_added,0) AS "poolAdded",
                  (SELECT ra.reason FROM remote_accounts ra WHERE ra.resolved_at IS NULL AND
                      (ra.user_id=t.user_id OR (t.user_id IS NULL AND ra.handle=t.handle
                       AND (ra.user_id IS NULL OR t.state='disabled'))) ORDER BY observed_at DESC LIMIT 1) AS "remoteState",
                  a.id author_id,a.handle author_handle,a.name author_name,profile_media(a.id,'avatar') author_avatar,
                  a.profile author_profile,
                  (EXISTS(SELECT FROM protected_authors pa WHERE pa.user_id=t.user_id)
                   OR (t.user_id IS NULL AND EXISTS(SELECT FROM remote_accounts ra
                       WHERE ra.handle=t.handle AND ra.reason='protected' AND ra.resolved_at IS NULL))) author_protected
           FROM targets t LEFT JOIN current_authors a ON a.id=t.user_id
           LEFT JOIN (
               SELECT payload->>'handle' AS handle,
                      coalesce(payload->>'anchorUserId',payload->>'userId',payload->'pool'->>'uid') AS uid,
                      count(*) FILTER (WHERE payload->>'backlog'='true') AS n,
                      max(CASE WHEN payload->>'backlog' IS DISTINCT FROM 'true'
                               AND payload->'pool'->>'added' ~ '^[1-9][0-9]{0,11}$'
                               AND payload->'pool'->>'uid'=coalesce(payload->>'anchorUserId',
                                   payload->>'userId',payload->'pool'->>'uid')
                               THEN (payload->'pool'->>'added')::bigint END) AS pool_added
               FROM jobs WHERE %s AND job_type='timeline' AND state IN ('ready','leased')
                 AND payload->>'source'='fxembed' AND (payload->>'backlog'='true' OR payload ? 'pool')
                 AND NOT payload ?| ARRAY['privateUid','mark','retiredReason','loginRequired','requiresLogin']
                 AND NOT starts_with(dedupe_key,'enrich:')
               GROUP BY 1,2
           ) history ON t.source='fxembed' AND history.handle=t.handle AND history.uid=t.user_id
        """ + where + " ORDER BY t.handle" + (" LIMIT 3" if preview else ""),
        params,
    ).fetchall()
    for row in rows:
        if not include_history:
            del row["historyJobs"], row["poolAdded"]
        attach_author(row, row["handle"])
    return timestamps(rows)


def _watch_ids(args):
    raw = args.get("watch", "")
    if not raw:
        return []
    # Keep the current page and up to five tracked rows live, never lift
    # the ordinary visibility rules or allow an unbounded lookup.
    fields = raw.split(",")
    if len(fields) > PAGE_SIZE + 5 or any(
        not re.fullmatch(r"[1-9][0-9]{0,18}", part) or int(part) >= 2**63 for part in fields
    ):
        raise ValueError("跟踪的任务编号无效。")
    return list(dict.fromkeys(map(int, fields)))


def _describe_job(job):
    names = source_registry.public_labels()
    job["requestSource"] = names.get(job.pop("active_provider"))
    ready = job.pop("ready_sources", None) or []
    job["readySources"] = [names[key] for key in ready]
    if ready:
        job["requestSource"] = names[ready[0]] if len(ready) == 1 else None
    missing = job.pop("review_missing", None)
    if missing and job.get("error") in ("source_check", "source_unconfirmed", "sources_missing"):
        job["missingSources"] = [names[key] for key in names if key in missing]
    denied = job.pop("review_denied", None)
    if denied and job.get("error") in ("source_check", "source_unconfirmed", "sources_forbidden", "issuer_retry"):
        job["reviewSources"] = [names[key] for key in names if key in denied]
    more = job.pop("pool_more")
    preferred = job.pop("preferred")
    pages = job.pop("pool_pages")
    route = job.pop("pool_route")
    added = job.pop("pool_added")
    retry = job.pop("pool_retry")
    job["poolProgress"] = {
        "pages": pages, "added": added, "hasMore": more,
        "route": route if route in ("replies", "media", "statuses", "articles") else None,
        "preferred": preferred, "retryAt": retry.isoformat() if retry else None,
    } if more or pages is not None else None
    waiting = job.pop("waiting")
    blocked = job.pop("blocked")
    checking = job.pop("checking", False)
    if job["state"] != "ready":
        stage = {"leased": "running", "succeeded": "done"}.get(job["state"], "paused")
    elif checking:
        stage = "checking"
    elif blocked:
        stage = "cooling"
    elif job["autoRetry"]:
        stage = "retry"
    elif waiting and not job["hasProgress"]:
        stage = "scheduled"
    else:
        stage = "continue" if job["hasProgress"] else "new"
    job["queueStage"] = stage
    attach_author(job, job["target"] if job["mode"] != "status" else None)


def dashboard(db, args, *, private=None):
    if private is None:
        private = private_targets.list_targets(db)
    # Use the same eligibility snapshot as the dedicated section, before
    # pagination. Ambiguous/disabled subjects still need a public control.
    private_handles = {i["target"].lower() for i in private if i["kind"] == "timeline"}
    hidden = ([int(i["id"]) for i in private], list(private_handles))
    limits, route_cooldowns, pool_gates = {}, [], {}
    peers = source_registry.peers()
    labels = {node.provider: node.series for node in peers}
    for row in db.execute(
        """SELECT provider,retry_at AS "until",NULL AS source,NULL AS route,NULL AS pagination,
                  NULL AS level,NULL AS "lastError",NULL AS probing
           FROM provider_cooldowns
           WHERE (provider IN ('fxembed','fxembed_mirror','fxembed_pool')
                  OR starts_with(provider,'fxembed_pool:') OR starts_with(provider,'fxembed_node:')) AND retry_at>now()
           UNION ALL
           SELECT NULL,retry_at,source,route,pagination,level,last_error_code,probing
           FROM timeline_health WHERE retry_at>now()
           ORDER BY "until",source,route"""
    ):
        provider = row.pop("provider")
        if provider and provider.startswith("fxembed_pool:"):
            route = provider.split(":")[-1]
            if provider in pool_limits.keys(route):
                # Rows arrive in deadline order. A hard and a soft wait may
                # overlap, but only the later deadline gates this operation.
                row.update(source="pool", route=route, pacing=provider.startswith("fxembed_pool:pace:"))
                pool_gates[route] = row
        elif provider is not None:
            limits[provider] = row["until"].isoformat()
        elif not row["source"].startswith("node_") or row["source"] in labels.values():
            route_cooldowns.append(row)
    selected = args.get("filter", "all")
    watch = _watch_ids(args)
    if selected not in ("all", "retry", "running", "queued", "first") and selected not in STATES:
        raise ValueError("未知的任务筛选条件。")
    page = args.get("page", "1")
    if not re.fullmatch(r"[1-9][0-9]{0,6}", page):
        raise ValueError("页码无效。")
    counts = {key: 0 for key in STATES}
    running_sources = dict.fromkeys(source_registry.public_labels().values(), 0)
    # Resolve only live leases or existing issuer-bound cursors. These maps
    # never leave the server. Avoid any extra cursor lookup on default setups.
    affinity = ""
    if peers:
        leases = sql.Literal(Jsonb({n.series: n.provider for n in peers})).as_string()
        issuers = sql.Literal(Jsonb({n.issuer: n.provider for n in peers})).as_string()
        affinity = f"""
            WHEN j.state='leased' AND starts_with(j.lease_owner,'node_')
                THEN coalesce({leases}::jsonb->>split_part(j.lease_owner,'/',1),t.provider)
            WHEN j.state='ready' AND j.payload ? 'readerIssuer'
                AND EXISTS (SELECT FROM source_progress pin WHERE pin.scope=t.scope AND pin.cursor IS NOT NULL)
                THEN coalesce({issuers}::jsonb->>(j.payload->>'readerIssuer'),t.provider)"""
    activity = {"running": 0, "queued": 0, "retrying": 0, "nextRetryAt": None, "nextQueuedAt": None}
    pool_enabled = pool_client.enabled()
    if pool_enabled:
        route_cooldowns.extend(pool_gates.values())
    mirror_enabled = bool(sources.secondary_origin())
    breakdown = {
        "first": 0, "fresh": 0, "continuing": 0, "otherQueued": 0, "queuedCooling": 0, "retryCooling": 0, "retryScheduled": 0,
        "retryDue": 0, "queuedDue": 0, "history": 0, "replies": 0, "accounts": 0, "timelines": 0,
    }
    # Classify only open tasks and potential gaps. Successful receipts are
    # compact, ordered independently and never expand JSON until displayed.
    include_history = selected in ("done", "all")
    advanced = """(coalesce(p.pages,0)>0 OR p.cursor IS NOT NULL
        OR coalesce(j.payload->'pool' ?| ARRAY['pages','profile'],false)
        OR coalesce(j.payload->'mirror'->>'state' IN ('profile','supplement'),false))"""
    visible = "WITH " + pending.GAPS + """, open_jobs AS MATERIALIZED (
        SELECT j.job_id,j.updated_at,j.state AS job_state,t.provider,t.mode,t.target,
            CASE WHEN j.state='ready' THEN t.scope END AS scope,
            gate.preferred,
            (j.state IN ('ready','leased') AND j.priority=%s AND t.mode IN ('timeline','status')) AS first_capture,
            CASE WHEN gate.preferred OR (t.provider='fxembed' AND j.state='leased' AND starts_with(j.lease_owner,'pool-'))
                THEN 'fxembed_pool'
            WHEN t.provider='fxembed' AND (
                (j.state='leased' AND starts_with(j.lease_owner,'mirror-'))
                OR (%s AND t.mode='status' AND j.payload->>'mirrorCursor'='true'
                    AND j.state<>'succeeded' AND EXISTS (
                        SELECT FROM source_progress pin WHERE pin.scope=t.scope AND pin.cursor IS NOT NULL)))
                THEN 'fxembed_mirror' """ + affinity + """ ELSE t.provider END AS active_provider,
            (j.state='ready' AND NOT gate.preferred AND j.last_error_code IS NOT NULL AND j.attempts>0
                AND j.last_error_code NOT IN ('page_budget','route_cooling')) AS retry,
            j.state AS bucket,
            coalesce(j.payload->>'backlog'='true',false) OR t.mode='window' AS independent
        -- Long pagination histories live out of line. Extract the document
        -- once per task before applying the many visibility predicates.
        -- OFFSET 0 keeps the planner from inlining each JSON access again.
        FROM (
            SELECT job_id,job_type,state,priority,attempts,lease_owner,updated_at,created_at,last_error_code,
                   payload #> ARRAY[]::text[] AS payload
            FROM jobs
            WHERE state<>'succeeded' AND job_type IN ('timeline','window','status')
                AND last_error_code IS DISTINCT FROM 'merged_sweep'
            OFFSET 0
        ) j
        CROSS JOIN LATERAL (SELECT j.job_type AS mode,j.payload->>'source' AS provider,
            coalesce(j.payload->>'handle',j.payload->>'id') AS target,
            coalesce(j.payload->>'scope',j.job_id::text)||':'||(j.payload->>'source') AS scope) t
        CROSS JOIN LATERAL (SELECT coalesce(%s AND j.state='ready' AND t.provider='fxembed'
            AND j.payload->'pool' ? 'next'
            AND ((t.mode='timeline' AND j.payload->'pool'->>'route'=coalesce(j.payload->>'profileRoute',
                CASE WHEN j.payload->'pool'->>'route'='statuses' THEN 'statuses' ELSE 'replies' END))
              OR (t.mode='status' AND j.payload->'pool'->>'post'=t.target
                  AND j.payload->'pool'->>'ranking'=coalesce(j.payload->>'ranking','likes')))
            AND CASE WHEN j.payload->'pool'->>'holdUntil' ~ '^[0-9]{1,12}$'
                     THEN (j.payload->'pool'->>'holdUntil')::bigint>extract(epoch FROM now())
                     ELSE false END
            AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed_pool' AND retry_at>now())
            AND """ + pool_limits.ticket("j") + """
            AND j.last_error_code IS DISTINCT FROM 'http_403',false) AS preferred) gate
        WHERE NOT (""" + pending.HIDDEN + """)
          AND NOT j.job_id=ANY(%s::bigint[])
          AND NOT (t.mode='timeline' AND lower(t.target)=ANY(%s::text[]))
          AND NOT (t.mode='status' AND EXISTS (SELECT FROM exclusions e WHERE e.post_id=t.target))
    ), completed AS NOT MATERIALIZED (
        SELECT t.* FROM collection_history t
        WHERE t.listed AND NOT t.job_id=ANY(%s::bigint[])
          AND NOT (t.mode='timeline' AND lower(t.target)=ANY(%s::text[]))
          AND NOT (t.mode='status' AND EXISTS (SELECT FROM exclusions e WHERE e.post_id=t.target))
    ), incomplete AS MATERIALIZED (
        SELECT h.job_id,h.updated_at,h.provider,h.mode,h.target,h.independent
        FROM completed h JOIN gaps g ON g.scope=h.scope
        """ + pending.COVERAGE_CHECKS + """ h.mode='timeline' AND checks.handle=h.target AND checks.uid=h.uid
        WHERE """ + pending.needs_coverage(receipt=True) + """
    ), visible AS MATERIALIZED (
        SELECT * FROM open_jobs
        UNION ALL
        SELECT i.job_id,i.updated_at,'succeeded',i.provider,i.mode,i.target,
               NULL,false,false,i.provider,false,'partial',i.independent
        FROM incomplete i WHERE i.independent OR i.job_id IN (
            SELECT max(n.job_id) FROM (
                -- A candidate already appears in its own group, so an older
                -- receipt cannot win. With no candidates the scan is empty.
                SELECT job_id,provider,mode,target FROM completed WHERE NOT independent
                  AND job_id >= (SELECT min(job_id) FROM incomplete WHERE NOT independent)
                UNION ALL
                SELECT job_id,provider,mode,target FROM open_jobs WHERE NOT independent
            ) n WHERE (n.provider,n.mode,n.target) IN (
                SELECT provider,mode,target FROM incomplete WHERE NOT independent
            ) GROUP BY n.provider,n.mode,n.target
        )
    ), history AS NOT MATERIALIZED (
        SELECT * FROM completed WHERE job_id NOT IN (SELECT job_id FROM incomplete)
    ), history_size AS MATERIALIZED (
        -- A scope is unique in source_progress and checks groups by owner.
        -- Each incomplete row therefore removes exactly one completed receipt.
        SELECT count(*)-(SELECT count(*) FROM incomplete) AS n FROM completed
    )"""
    # Keep the global schedule and the rows on this page consistent with claim().
    series = source_admission.health_series(sql.SQL("r.active_provider")).as_string()
    cooldowns = f"""
      LEFT JOIN provider_cooldowns c ON c.provider=r.active_provider
      LEFT JOIN timeline_health h ON h.source={series} AND h.retry_at>now()
          AND h.route=j.payload->>'profileRoute' AND h.pagination=(p.cursor IS NOT NULL)
          AND r.mode='timeline' AND r.job_state='ready'"""
    hidden = (FIRST_CAPTURE, mirror_enabled, pool_enabled, *hidden, *hidden)
    # Only consult the claim predicates during a direct reader cooldown. Share
    # the result across totals and rows, counting each eligible job just once.
    choices = "NULL::text[]"
    official_limited = "fxembed" in limits or any(row["source"] == "official" for row in route_cooldowns)
    peer_limited = any(key in limits for key in labels) or any(row["source"] in labels.values() for row in route_cooldowns)
    if (official_limited or peer_limited) and (
        (pool_enabled and "fxembed_pool" not in limits) or (mirror_enabled and "fxembed_mirror" not in limits)
        or source_registry.peers()
    ):
        visible += """, alternates AS MATERIALIZED (
            SELECT job_id,array_agg(DISTINCT provider ORDER BY provider) AS choices
            FROM (""" + public_sources.ready_alternatives().as_string() + """) eligible GROUP BY job_id)"""
        cooldowns += """
          LEFT JOIN alternates alt ON alt.job_id=r.job_id AND r.job_state='ready'
              AND (r.active_provider='fxembed' OR starts_with(r.active_provider,'fxembed_node:'))
              AND (c.retry_at>now() OR h.retry_at>now())
              AND public_hold_until(j.payload) IS NULL"""
        choices = "alt.choices"
    waits = f"greatest(CASE WHEN {choices} IS NULL THEN greatest(c.retry_at,h.retry_at) END,public_hold_until(j.payload))"
    ticket_due = f"to_timestamp(({pool_limits.ticket_due('j')})::double precision)"
    run_after = f"""greatest(CASE WHEN {choices} IS NOT NULL THEN now()
              WHEN r.preferred THEN greatest(now(), {ticket_due},
                   CASE WHEN {pool_limits.handoff_ready('j')} THEN now() ELSE j.run_after END)
              ELSE j.run_after END,{waits})"""
    # Both totals and page selection consume one classification. Clamp the
    # offset in SQL so a shrinking queue never needs a second page request.
    jobs = db.execute(
        visible
        + f""", summary AS (
        SELECT bucket AS job_state,false AS retry,count(*) n,NULL::timestamptz AS next_at,
               count(*) FILTER (WHERE active_provider='fxembed') AS official,
               count(*) FILTER (WHERE active_provider='fxembed_mirror') AS mirror,
               count(*) FILTER (WHERE active_provider='fxembed_pool') AS pool,
               array_agg(active_provider) FILTER (WHERE job_state='leased'
                   AND starts_with(active_provider,'fxembed_node:')) AS peers,
               count(*) FILTER (WHERE first_capture) AS first_count,0 AS advanced,0 AS cooling,0 AS due,0 AS history,0 AS replies,0 AS accounts,0 AS timelines
        FROM visible WHERE job_state<>'ready' GROUP BY bucket
        UNION ALL
        SELECT 'succeeded',false,n,NULL,0,0,0,NULL,0,0,0,0,0,0,0,0 FROM history_size
        UNION ALL
        SELECT r.job_state,r.retry,count(*) n,min({run_after}) AS next_at,0,0,0,NULL,
               count(*) FILTER (WHERE r.first_capture),
               count(*) FILTER (WHERE NOT r.first_capture AND {advanced}),
               count(*) FILTER (WHERE {waits}>now()),
               count(*) FILTER (WHERE {run_after}<=now()),
               count(*) FILTER (WHERE j.payload->>'backlog'='true'),
               count(*) FILTER (WHERE j.payload ?| ARRAY['replyQueue','replyRechecks']),
               count(DISTINCT r.target) FILTER (WHERE r.mode='timeline'),count(*) FILTER (WHERE r.mode='timeline')
        FROM visible r JOIN jobs j ON j.job_id=r.job_id AND j.state='ready'
        LEFT JOIN source_progress p ON p.scope=r.scope
        {cooldowns}
        WHERE r.job_state='ready' GROUP BY GROUPING SETS ((r.job_state,r.retry),())
      ), matching AS MATERIALIZED (
        SELECT job_id,updated_at FROM visible
        WHERE (%s OR bucket=ANY(%s) OR (%s AND retry) OR (%s AND job_state='leased')
               OR (%s AND job_state='ready' AND NOT retry) OR (%s AND first_capture))
      ), recent AS MATERIALIZED (
        SELECT job_id FROM (
            SELECT job_id,updated_at FROM matching
            UNION ALL
            SELECT job_id,updated_at FROM history WHERE %s
        ) items ORDER BY updated_at DESC,job_id DESC LIMIT %s
        OFFSET (SELECT least(%s,greatest((SELECT count(*) FROM matching)
                       + CASE WHEN %s THEN n ELSE 0 END - 1,0)/%s*%s) FROM history_size)
      ), current_work AS (
        SELECT DISTINCT ON (active_provider) job_id FROM visible
        WHERE job_state='leased' AND (active_provider IN ('fxembed','fxembed_pool','fxembed_mirror')
            OR starts_with(active_provider,'fxembed_node:'))
        ORDER BY active_provider,updated_at DESC,job_id DESC
      ), page_keys AS MATERIALIZED (
        SELECT job_id FROM recent UNION SELECT unnest(%s::bigint[]) UNION SELECT job_id FROM current_work
      ), listed AS MATERIALIZED (
        SELECT v.*,recent.job_id IS NOT NULL AS on_page
        FROM (
            SELECT v.* FROM page_keys k JOIN visible v USING(job_id)
            UNION ALL
            SELECT h.job_id,h.updated_at,'succeeded',h.provider,h.mode,h.target,
                   NULL,false,false,h.provider,false,'succeeded',h.independent
            FROM page_keys k JOIN history h USING(job_id)
        ) v LEFT JOIN recent USING(job_id)
        -- Tell the planner the bound before joining profiles, posts and progress.
        -- At most one page, every watched ID and one row per public source.
        LIMIT %s
      ), details AS (
      SELECT r.job_id::text id,r.mode,r.target,r.provider,r.job_state state,j.last_error_code error,
             j.payload ? 'unreadExhausted' AS "unreadExhausted",
             j.payload ? 'checkpointExhausted' AS "checkpointExhausted",
             j.payload->'publicReview'->'denied' AS review_denied,
             j.payload->'publicReview'->'missing' AS review_missing,
             CASE WHEN j.last_error_code='reply_scope_changed' AND j.payload ? 'replyQueue'
               THEN CASE
                 WHEN EXISTS (SELECT FROM remote_posts rp WHERE rp.post_id=r.target AND rp.resolved_at IS NULL)
                   THEN 'unavailable'
                 WHEN EXISTS (SELECT FROM public_reply_targets rp WHERE rp.post_id=r.target
                      AND rp.user_id=j.payload->>'userId' AND rp.handle=j.payload->>'replyHandle')
                   THEN 'eligible'
                 ELSE 'inactive' END END AS "replyScope",
             public_hold_until(j.payload) IS NOT NULL AS "targetLimited",
             (j.last_error_code='source_check' AND
                 (j.payload->'publicReview'->>'until')::bigint>extract(epoch FROM now())) AS checking,
             r.on_page,r.preferred,r.first_capture AS "firstCapture",{advanced} AS "hasProgress",
             (j.state IN ('ready','leased') AND j.payload ? 'deferredRoute') AS "deferredHistory",
             {run_after}>now() AS waiting,coalesce({waits}>now(),false) AS blocked,
             j.payload->'pool'->>'route' AS pool_route,coalesce(j.payload->'pool' ? 'next',false) AS pool_more,
             (j.payload->'pool'->>'pages')::int AS pool_pages,coalesce((j.payload->'pool'->>'added')::int,0) AS pool_added,
             {ticket_due} AS pool_retry,
             r.active_provider,
             r.retry AS "autoRetry", j.payload->'mirror' AS mirror,
             r.bucket='partial' AS "needsCoverage",
             CASE WHEN r.bucket='partial' AND t.state='waiting'
                  AND t.capture_policy->>'scheduled' IS DISTINCT FROM 'false' THEN t.next_sync END AS "nextSync",
             j.payload->'replyRechecks' AS "replyRechecks",
             j.payload->>'coverageCheck' AS "coverageCheck",
             NULL::timestamptz AS "recheckAfter",
             j.payload ? 'replyQueue' AS "replyQueue", j.payload->'replyExpected' AS "replyExpected",
             {choices} AS ready_sources,
             CASE WHEN {choices} IS NULL THEN h.retry_at END AS "routeCoolingUntil",
             r.updated_at AS "updatedAt",{run_after} AS "runAfter",j.attempts,j.max_attempts AS "maxAttempts",
             task.requested_from AS "requestedFrom",task.requested_until AS "requestedUntil",
             p.state AS progress,coalesce(p.pages,0) pages,p.observed_from AS "observedFrom",p.observed_until AS "observedUntil",
             p.endpoint,p.reply_count AS "replyCount",p.direct_reply_count AS "directReplyCount",
             p.reported_replies AS "reportedReplies",p.reply_state AS "replyState",
             j.payload->'reportedStatuses' AS "reportedStatuses",
             j.payload->'reportedMedia' AS "reportedMedia",
             j.payload->>'recoveryRoute' AS "recoveryRoute",
             a.id author_id,a.handle author_handle,a.name author_name,profile_media(a.id,'avatar') author_avatar,
             a.profile author_profile,
             (EXISTS(SELECT FROM protected_authors pa WHERE pa.user_id=coalesce(a.id,t.user_id))
              OR (t.user_id IS NULL AND EXISTS(SELECT FROM remote_accounts ra
                  WHERE ra.handle=t.handle AND ra.reason='protected' AND ra.resolved_at IS NULL))) author_protected,
             CASE WHEN r.mode='timeline' AND j.payload ? 'anchorUserId' THEN
               (SELECT count(DISTINCT displayed_post_id) FROM timeline_events
                 WHERE owner_user_id=(j.payload->>'anchorUserId')) END AS "archivedPosts",
             root.post_id IS NOT NULL AS saved
      FROM listed r JOIN jobs j USING(job_id) JOIN collection_tasks task USING(job_id)
      LEFT JOIN source_progress p ON p.scope=task.scope
      {cooldowns}
      LEFT JOIN posts root ON r.mode='status' AND root.post_id=r.target AND NOT root.is_stub
      LEFT JOIN targets t ON r.mode<>'status' AND t.handle=r.target
      LEFT JOIN current_authors a ON a.id=CASE WHEN r.mode='status' THEN root.author_user_id
          ELSE coalesce(j.payload->>'anchorUserId',j.payload->>'userId',t.user_id) END
      )
      SELECT CASE WHEN row_number() OVER by_recency=1 THEN (SELECT json_agg(summary) FROM summary) END AS totals,
             details.*
      FROM (VALUES (1)) AS always(one) LEFT JOIN details ON true
      WINDOW by_recency AS (ORDER BY details."updatedAt" DESC,details.id::bigint DESC)
      ORDER BY details."updatedAt" DESC,details.id::bigint DESC""",
        (
            *hidden,
            selected == "all",
            STATES.get(selected, []),
            selected == "retry",
            selected == "running",
            selected == "queued",
            selected == "first",
            include_history,
            PAGE_SIZE,
            (int(page) - 1) * PAGE_SIZE,
            include_history,
            PAGE_SIZE,
            PAGE_SIZE,
            watch,
            PAGE_SIZE + len(watch) + len(running_sources),
        ),
    ).fetchall()
    # Send the aggregate exactly once, even for a filter with no matching row.
    for row in jobs[0]["totals"]:
        if row["job_state"] is None:
            breakdown.update(accounts=row["accounts"], timelines=row["timelines"])
            continue
        # Replenished comment reviews and timer-driven heads often have no
        # page yet. Only the scheduler's actual first-capture cohort counts.
        breakdown["first"] += row["first_count"]
        if row["job_state"] == "leased":
            activity["running"] = row["n"]
            running_sources.update({key: row[key] for key in source_registry.PUBLIC_LABELS.values()})
            for key in row.get("peers") or []:
                running_sources[labels[key]] += 1
        elif row["job_state"] == "ready":
            breakdown["history"] += row["history"]
            breakdown["replies"] += row["replies"]
            if row["retry"]:
                breakdown.update(retryCooling=row["cooling"], retryDue=row["due"],
                                 retryScheduled=row["n"]-row["cooling"]-row["due"])
            else:
                breakdown.update(continuing=row["advanced"], fresh=row["first_count"],
                                 otherQueued=row["n"]-row["advanced"]-row["first_count"],
                                 queuedCooling=row["cooling"], queuedDue=row["due"])
            activity["retrying" if row["retry"] else "queued"] = row["n"]
            activity["nextRetryAt" if row["retry"] else "nextQueuedAt"] = datetime.fromisoformat(row["next_at"]).isoformat()
        for key, states in STATES.items():
            if row["job_state"] in states:
                counts[key] += row["n"]
    counts["all"] = sum(counts.values())
    partial_tabs = {"retry": "retrying", "running": "running", "queued": "queued"}
    if selected == "first":
        total = breakdown["first"]
    else:
        total = activity[partial_tabs[selected]] if selected in partial_tabs else counts[selected]
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(int(page), pages)
    primary, watched = [], []
    current_work = {}
    for job in jobs:
        if job["id"] is None:
            continue
        del job["totals"]
        _describe_job(job)
        source = job["requestSource"]
        if job["state"] == "leased" and source and source not in current_work:
            # Only expose the public identity and the checkpoint for this source.
            pool = job["poolProgress"] or {}
            current_work[source] = {
                "id": job["id"], "mode": job["mode"],
                "handle": (job["author"] or {}).get("handle"),
                "pages": (pool.get("pages") or 0) if source == "pool" else job["pages"],
            }
        if job.pop("on_page"):
            primary.append(job)
        elif int(job["id"]) in watch:
            watched.append(job)
    metrics = queue_metrics.dashboard(db, primary + watched)
    tracked = targets(db, include_history=True)
    return {
        "jobs": timestamps(primary),
        "currentWork": current_work,
        "watched": timestamps(watched),
        "breakdown": breakdown,
        "metrics": metrics,
        "targets": [row for row in tracked if row["handle"].lower() not in private_handles],
        "privatePolicies": {
            row["handle"].lower(): row["capturePolicy"]
            for row in tracked if row["handle"].lower() in private_handles
        },
        "counts": counts,
        "retryCount": activity["retrying"],
        "activity": activity,
        "page": page,
        "pages": pages,
        "interval": interval(),
        "timelineRequests": source_diagnostics.recent()[:16],
        "officialInterval": sources.public_interval(True),
        "sourceWorkers": media_queue.source_workers(),
        "poolCapacity": media_queue.pool_capacity() if pool_enabled else None,
        "poolWorkers": media_queue.pool_workers() if pool_enabled else 0,
        "poolRpm": pool_client.request_rpm() if pool_enabled else 0,
        "mirrorInterval": sources.public_interval(False) if mirror_enabled else None,
        "dualSource": mirror_enabled,
        "poolEnabled": pool_enabled,
        "poolArticles": pool_enabled and pool_client.articles_enabled(),
        "runningSources": running_sources,
        "officialEnabled": source_registry.source("official").enabled,
        "peerSources": {series: {"until": limits.get(key)} for key, series in labels.items()},
        "providerCoolingUntil": limits.get("fxembed"),
        "mirrorCoolingUntil": limits.get("fxembed_mirror") if mirror_enabled else None,
        "poolCoolingUntil": limits.get("fxembed_pool"),
        "routeCooldowns": timestamps(route_cooldowns),
        "syncSeconds": max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))),
        "pageBudget": source_schedule.quantum(),
        "paidFallback": bool(
            os.getenv("TWITTERAPI_IO_KEY") and os.getenv("ARCHIVE_ENABLE_PAID_FALLBACK") == "1"
        ),
    }

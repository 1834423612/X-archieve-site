"""Explicit, owner-authorized single-page reads. Never called by the automatic collector."""

import fcntl
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import time
from contextlib import contextmanager
from datetime import datetime, timedelta

from flask import Blueprint, jsonify, request
from psycopg.errors import DeadlockDetected, LockNotAvailable, SerializationFailure

from . import (
    capture_plan,
    private_reposts,
    remote_state,
    site_auth,
    source_manager,
    source_registry,
    supervisor,
)
from .database import ROOT, connect
from .evidence import is_recommendation
from .fx_profile import biography, snapshot_profile
from .ingest import (
    clean_author,
    guard,
    handle,
    identifier,
    ingest_page,
    observation,
    upsert_author,
)
from .private_targets import list_targets, lookup
from .quality import original_profile
from .source_policy import rate_limited
from .sources import convert

STATE = ROOT / ".state" / "private-fx"
FX = ROOT.parent / "FxEmbed"

LOCK = 735399442
QUOTA_MESSAGE = "本期额度已用完，已保存进度并停止。"
private_fx = Blueprint("private_fx", __name__, url_prefix="/api/private-fx")


class Refused(Exception):
    def __init__(self, message, code=409, seconds=0, *, reason=None, until=None):
        super().__init__(message)
        self.code = code
        self.seconds = seconds
        self.reason = reason
        self.until = until


def secure(path, directory=False):
    info = path.lstat()
    if (
        info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or (
            not stat.S_ISDIR(info.st_mode)
            if directory
            else not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
        )
    ):
        raise OSError("Unsafe private file")


def initialize():
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    secure(STATE, True)


def session_tag():
    try:
        if not os.environ.get("ARCHIVE_API_SOCKET") or not (STATE / "enabled").is_file():
            return None
        secure(STATE, True)
        secure(STATE / "enabled")
        secure(FX / "private-x", True)
        bundle = FX / "private-x" / "credentials.enc.json"
        secure(bundle)
        secure(bundle.with_name(".credential-key"))
        if not (FX / "tools/dist/private-provider.mjs").is_file() or not shutil.which("node"):
            return None
        # Identify a replaced encrypted bundle without opening the account or key.
        return hashlib.sha256(bundle.read_bytes()).hexdigest()
    except OSError:
        return None


def launch(payload=None):
    # Private FxEmbed has no listener. argv, logs and the child environment carry
    # neither user input nor archive/Cloudflare credentials.
    runner = shutil.which("node")
    if not runner:
        raise OSError("Missing node runtime")
    check = payload is None
    result = subprocess.run(
        [runner, "tools/private-read.mjs", *(["--check"] if check else [])],
        input=b"" if check else json.dumps(payload).encode(),
        cwd=FX,
        env={"PATH": os.environ.get("PATH", "/usr/bin"), "LANG": "C.UTF-8"},
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=30,
        check=True,
    )
    if len(result.stdout) > 12 * 1024 * 1024:
        raise ValueError("Oversized response")
    data = json.loads(result.stdout)
    if not isinstance(data, dict) or type(data.get("code")) is not int:
        raise ValueError("Malformed response")
    return data


def _check_author(db, uid, name):
    # A protected post can reveal its author for the first time. Recheck any
    # opt-out by ID and, for unresolved handles, by name before persisting it.
    if db.execute(
        """
        SELECT 1 FROM targets WHERE state='disabled'
          AND (user_id=%s OR (user_id IS NULL AND handle=lower(%s)))
        UNION ALL SELECT 1 FROM remote_accounts WHERE reason='suspended' AND resolved_at IS NULL
          AND (user_id=%s OR (user_id IS NULL AND handle=lower(%s))) LIMIT 1
    """,
        (uid, name, uid, name),
    ).fetchone():
        raise Refused("作者已暂停或停用，未归档。")


def _progress(db, target, *, include_reposts=False):
    p = db.execute(
        """SELECT p.kind,p.subject,p.author_uid,p.cursor,p.seen,p.listing,p.include_reposts,a.handle
                  FROM private_fx_progress p
                  LEFT JOIN current_authors a ON a.id=p.author_uid
                  WHERE p.job_id=%s""",
        (target["id"],),
    ).fetchone()
    if p and (
        p["kind"] != target["kind"]
        or p["subject"] != target["target"]
        or (target["uid"] and target["uid"] != p["author_uid"])
    ):
        raise Refused("此前归档身份与当前目标不符。")
    uid = p["author_uid"] if p else target["uid"]
    name = target["target"] if target["kind"] == "timeline" else (p or {}).get("handle")
    if uid or name:
        _check_author(db, uid, name)
    return {
        "uid": uid,
        "includeReposts": p["include_reposts"] if p else include_reposts,
        "new": p is None,
        "cursor": p["cursor"] if p else None,
        "seen": p["seen"] if p else [],
        "listing": p["listing"] if p else capture_plan.initial_listing(target.get("capturePolicy", {})),
    }


def _switch_mode(db, target, include_reposts):
    """Swap complete listing checkpoints while retaining the shared verified author."""
    db.execute(
        """UPDATE private_fx_progress SET include_reposts=%s,
           other_mode=jsonb_build_object('listing',listing,'cursor',cursor,'seen',seen,
                                         'parked',parked,'has_posts',has_posts),
           listing=coalesce(other_mode->>'listing','replies'),
           cursor=other_mode->>'cursor',
           seen=ARRAY(SELECT jsonb_array_elements_text(other_mode->'seen')),
           parked=coalesce(other_mode->'parked','{}'::jsonb),
           has_posts=coalesce((other_mode->>'has_posts')::boolean,false)
           WHERE job_id=%s AND kind='timeline' AND include_reposts<>%s""",
        (include_reposts, target["id"], include_reposts),
    )


def _action(target, identified, more):
    if target["kind"] == "status":
        return "status"
    if not identified:
        return "profile"
    return "next" if more else "timeline"


def _payload(target, snapshot, action):
    if action != _action(target, snapshot["uid"], snapshot["cursor"]):
        raise Refused("查询步骤已改变，请刷新后再次确认。")
    if action == "profile":
        return {"kind": "profile", "target": handle(target["target"])}
    if action == "status":
        return {"kind": "status", "target": identifier(target["target"])}
    data = {"kind": "timeline", "target": "id:" + identifier(snapshot["uid"])}
    if snapshot.get("includeReposts"):
        data["includeReposts"] = True
    if action == "next":
        data["cursor"] = snapshot["cursor"]
        listing = snapshot.get("listing", "replies")
    else:
        from .private_routing import listings
        variants = listings(target.get("capturePolicy", {}))
        listing = snapshot["listing"] if snapshot.get("listing") in variants else variants[0]
    if listing != "replies":
        data["listing"] = listing
    return data


def _matched_posts(target, snap, data, *, db=None, article_listing=False):
    single = target["kind"] == "status"
    rows = [data.get("status")] if single else data.get("results")
    if not isinstance(rows, list) or len(rows) > 20:
        raise ValueError("Unexpected page")
    accepted = {}
    reposts = {}
    for row in rows:
        repost = isinstance(row, dict) and row.get("type") == "repost"
        if (
            not isinstance(row, dict)
            or (row.get("type") != "status" and not repost)
            or (
                repost
                and (single or db is None or not snap["uid"] or not snap.get("includeReposts"))
            )
            or is_recommendation(row)
            or row.get("reposted_by")
            or row.get("retweeted_tweet")
            or row.get("reposted_status")
        ):
            continue
        author = row.get("author")
        if not isinstance(author, dict) or is_recommendation(author):
            continue
        if single and row.get("id") != target["target"]:
            continue
        if snap["uid"] and author.get("id") != snap["uid"]:
            continue
        if not single and handle(author.get("screen_name")).lower() != target["target"].lower():
            continue
        if repost:
            event = private_reposts.wrapper(row)
            accepted[event["id"]] = event
            reposts[event["id"]] = row
            continue
        # Keep only the focal author's own rows. A quote can link an already
        # archived post but cannot add another account to the collection.
        converted = convert(row, False, include_context=False)
        if not converted:
            continue
        item = converted[0]
        if not (
            item.get("text") or item["media"] or item.get("article") or item.get("poll")
            or (article_listing and isinstance(row.get("article"), dict))
        ):
            continue
        accepted[item["id"]] = item
    if not accepted and (single or rows):
        if not single and any(isinstance(r, dict) and r.get("type") == "repost" for r in rows):
            if not snap.get("includeReposts"):
                raise Refused("当前任务未启用转推，收到的转推记录未保存。请核对本次归档范围。")
            raise Refused("无法核对转推者的账号 ID 和用户名。本页未保存，请核对绑定账号后再试。")
        if not single:
            raise Refused("本页没有可核对为目标作者的帖子。已保留此前归档，请核对绑定账号。")
        raise Refused(MESSAGES["mismatch"])
    items = list(accepted.values())
    if reposts:
        private_reposts.attach(db, items, reposts.values())
    return items


def _advance(snap, data, payload):
    if data.get("filterKind") == "unparsed" and not data.get("results"):
        # A later token would jump over a page that has never been decoded.
        return
    cursor = (data.get("cursor") or {}).get("bottom")
    if data.get("pageState") == "end" and not data.get("results"):
        cursor = None
    if not payload.get("cursor"):
        snap["seen"] = []
    if (
        not isinstance(cursor, str)
        or not cursor
        or len(cursor) > 4096
        or re.search(r"[\x00-\x1f\x7f]", cursor)
        or cursor in snap["seen"]
    ):
        cursor = None
    if cursor:
        snap["seen"].append(cursor)
    snap["cursor"] = cursor


def _include_pin(db, target, snap, raw, items):
    """A timeline can repeat the user's pin outside every paginated result."""
    if not isinstance(raw, dict) or not snap["uid"]:
        return None
    author = raw.get("author")
    if (
        not isinstance(author, dict)
        or author.get("id") != snap["uid"]
        or author.get("pinned_tweet_ids_str") != [raw.get("id")]
    ):
        return None
    # Apply exactly the same owner, recommendation and media validation as
    # for a normal row, without taking a slot from the twenty ordinary posts.
    pin = _matched_posts(target, snap, {"results": [raw]})[0]
    pid = pin["id"]
    if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
        return None
    if (
        not any(i["id"] == pid for i in items)
        and not db.execute(
            """SELECT 1 FROM private_fx_items i JOIN posts p USING(post_id)
           WHERE i.job_id=%s AND i.post_id=%s AND NOT p.is_stub AND p.author_user_id=%s""",
            (target["id"], pid, snap["uid"]),
        ).fetchone()
    ):
        items.append(pin)
    return author


def _archive(db, target, snap, payload, data, *, current_policy=None, manual=None):
    profile = payload["kind"] == "profile"
    timeline = target["kind"] == "timeline"
    items = []
    originals = []
    pinned_owner = None
    if profile:
        user = data.get("user") or data.get("profile")
        if (
            not isinstance(user, dict)
            or is_recommendation(user)
            or handle(user.get("screen_name")).lower() != target["target"].lower()
        ):
            raise Refused(MESSAGES["mismatch"])
        uid = identifier(user.get("id"))
        # The profile page may already know the author before this private
        # job has a binding. Compare both IDs before recording any observation.
        if (snap.get("uid") and uid != snap["uid"]) or (
            manual and manual.expected_uid and uid != manual.expected_uid
        ):
            raise Refused(MESSAGES["mismatch"])
        name = handle(user["screen_name"])
        _check_author(db, uid, name)
        author = clean_author(
            {
                "id": uid,
                "handle": name,
                "name": user.get("name"),
                "bio": biography(user),
                "avatar": original_profile(user.get("avatar_url")),
                "banner": original_profile(user.get("banner_url")),
            }
        )
        rid = observation(db, "fxembed", "fxembed-session-profile", "profile")
        upsert_author(db, author, rid, promote=True, raw_profile=snapshot_profile(user, uid), private=True)
        protected = user.get("protected") is True
    else:
        items = _matched_posts(
            target, snap, data, db=db, article_listing=bool(manual and manual.section == "articles")
        )
        if manual:
            items = manual.select(items)
        elif timeline:
            pinned_owner = _include_pin(db, target, snap, data.get("pinned"), items)
        if (
            not items
            and not db.execute("SELECT 1 FROM users WHERE user_id=%s", (snap["uid"],)).fetchone()
        ):
            return "empty", None, 0, False
        uid = items[0]["author"]["id"] if items else snap["uid"]
        name = handle(items[0]["author"]["handle"]) if items else target["target"]
        _check_author(db, uid, name)
        if db.execute(
            """SELECT 1 FROM posts WHERE post_id=ANY(%s) AND author_user_id<>%s LIMIT 1""",
            ([i["id"] for i in items], uid),
        ).fetchone():
            raise Refused(MESSAGES["mismatch"])
        protected = any(item["_evidence"]["author"].get("protected") is True for item in items)
        if timeline and not manual:
            _advance(snap, data, payload)
            # The session grant remains mandatory. A per-target selection may
            # only narrow it, never grant permission to read private reposts.
            items = capture_plan.selected(items, target.get("capturePolicy", {}))
            if current_policy is not None:
                items = capture_plan.selected(items, current_policy)
        if items:
            # Validate and bind the outer identity above. Only now select the
            # independently verified original as the body of each repost.
            originals = [item["_original"] for item in items if "_original" in item]
            items = [item for item in items if "_original" not in item]
            saved = ingest_page(
                db,
                {"posts": items + originals},
                "fxembed",
                endpoint="fxembed-session",
                profile_ids={uid, *(item["author"]["id"] for item in originals)},
            )
            if (
                not saved["saved"]
                and not db.execute("SELECT 1 FROM users WHERE user_id=%s", (uid,)).fetchone()
            ):
                return "empty", None, 0, False
    if timeline:
        if not db.execute(
            """UPDATE targets SET user_id=%s WHERE handle=lower(%s)
                AND state<>'disabled' AND (user_id IS NULL OR user_id=%s) RETURNING handle""",
            (uid, name, uid),
        ).fetchone():
            raise Refused(MESSAGES["mismatch"])
        if not manual or profile:
            remote_state._profile_pin(db, uid, name, user if profile else pinned_owner, items)
    if protected or target["reason"] == "protected":
        remote_state.mark_protected(db, uid, name)
    # A first manual read needs the ownership row for private item visibility.
    # Existing listing modes, cursors and coverage belong to the regular grant.
    if not manual or snap["new"]:
        listing = snap.get("listing", "replies")
        if not manual and payload["kind"] == "timeline":
            listing = payload.get("listing", "replies")
        db.execute(
            """INSERT INTO private_fx_progress(job_id,kind,subject,author_uid,cursor,seen,listing)
                VALUES (%s,%s,%s,%s,%s,%s,%s)
                ON CONFLICT(job_id) DO UPDATE SET cursor=excluded.cursor,seen=excluded.seen""",
            (target["id"], target["kind"], target["target"], uid, snap["cursor"], snap["seen"], listing),
        )
    if items:
        db.execute(
            """INSERT INTO private_fx_items(job_id,post_id)
            SELECT %s,post_id FROM posts WHERE post_id=ANY(%s) AND NOT is_stub AND author_user_id=%s
            AND NOT EXISTS(SELECT FROM exclusions x WHERE x.post_id=posts.post_id)
            ON CONFLICT DO NOTHING""",
            (target["id"], [i["id"] for i in items], uid),
        )
    private_reposts.link(db, target["id"], uid, originals)
    count = db.execute(
        """SELECT count(*)+(SELECT count(*) FROM private_fx_reposts WHERE job_id=%s) AS n
           FROM private_fx_items JOIN posts USING(post_id) WHERE job_id=%s AND NOT is_stub""",
        (target["id"], target["id"]),
    ).fetchone()["n"]
    result = "ok" if profile or ((items or originals) and saved["saved"]) else "empty"
    return result, uid, count, bool(snap["cursor"])


def interval():
    return source_registry.source("private").interval()


def _reader(payload):
    reader = source_registry.source("private")
    operation = source_registry.personal_operation(payload)
    if not reader.permits(operation):
        raise Refused("当前个人来源未启用这项查询，未发送请求。")
    return reader, operation


def read_granted(seq, tag, payload):
    """Only after the current actor, target, session and reservation were checked."""
    if not seq or not tag:
        raise Refused("尚未获得本次查询授权。")
    reader, operation = _reader(payload)
    return source_manager.run(reader, operation, lambda: launch(payload), scope="personal")


def _budget(db, tag):
    reader = source_registry.source("private")
    row = db.execute(
        """
        WITH t AS (SELECT clock_timestamp() AS n),
        attempts AS (SELECT started_at,finished_at,result,binding_handle FROM private_fx_requests,t
                     WHERE started_at>n-interval '24 hours'),
        recent AS (SELECT started_at FROM attempts WHERE binding_handle IS NULL)
        SELECT n,
          (SELECT max(coalesce(finished_at,started_at)) FROM attempts) AS latest,
          (SELECT max(started_at) FROM attempts WHERE result='running' AND finished_at IS NULL) AS pending,
          (SELECT count(*) FROM recent WHERE started_at>n-interval '1 minute') AS minute,
          (SELECT started_at FROM recent ORDER BY started_at DESC OFFSET %s LIMIT 1) AS minute_edge,
          (SELECT count(*) FROM recent) AS daily,
          (SELECT count(*) FROM recent WHERE started_at>n-interval '1 hour') AS hourly,
          (SELECT started_at FROM recent ORDER BY started_at DESC OFFSET %s LIMIT 1) AS hourly_edge,
          (SELECT started_at FROM recent ORDER BY started_at DESC OFFSET %s LIMIT 1) AS daily_edge,
          (SELECT max(pause_until) FROM private_fx_requests WHERE pause_until>n) AS pause,
          EXISTS(SELECT FROM private_fx_requests WHERE result='session' AND session_tag=%s) AS locked,
          (SELECT retry_at FROM provider_cooldowns WHERE provider='fxembed') AS provider
        FROM t""",
        (reader.rpm - 1, reader.hourly - 1, reader.daily - 1, tag),
    ).fetchone()
    now = row["n"]
    waits = []
    if row["pending"]:
        waits.append((row["pending"] + timedelta(minutes=2), "busy"))
    if row["minute_edge"]:
        waits.append((row["minute_edge"] + timedelta(minutes=1), "quota"))
    if row["latest"]:
        waits.append((row["latest"] + timedelta(seconds=reader.interval()), "interval"))
    for key, hours in (("hourly_edge", 1), ("daily_edge", 24)):
        if row[key]:
            waits.append((row[key] + timedelta(hours=hours), "quota"))
    if row["pause"]:
        waits.append((row["pause"], "rate"))
    # An expired global cooldown with no successful public probe still blocks the
    # personal session. Only a normal public request is allowed to lift it.
    if row["provider"]:
        waits.append((max(row["provider"], now + timedelta(seconds=1)), "provider"))

    def gate(*, binding):
        if row["locked"]:
            return "session", None
        active = [
            (deadline, reason)
            for deadline, reason in waits
            if deadline > now and not (binding and reason == "quota")
        ]
        if not active:
            return None, None
        deadline, reason = max(active)
        return reason, deadline.isoformat()

    block, until = gate(binding=False)
    binding_block, binding_until = gate(binding=True)
    # A simultaneous longer provider pause must not turn an exhausted
    # allowance into an automatic restart when the pause expires.
    quota_at = max((d for d, why in waits if why == "quota" and d > now), default=None)
    return {
        "enabled": bool(tag) and reader.enabled,
        "quotaAt": quota_at.isoformat() if quota_at else None,
        "interval": reader.interval(),
        "minuteLimit": reader.rpm,
        "minuteUsed": row["minute"],
        "hourlyLimit": reader.hourly,
        "limit": reader.daily,
        "used": row["daily"],
        "hourlyUsed": row["hourly"],
        "blocked": block,
        "nextAt": until,
        "bindingBlocked": binding_block,
        "bindingNextAt": binding_until,
    }


def _bound_handles(db, names):
    if not names:
        return set()
    return {
        r["binding_handle"]
        for r in db.execute(
            "SELECT binding_handle FROM private_fx_requests WHERE binding_handle=ANY(%s)", (names,)
        )
    }


def no_growth_pages(db, job_id, pages, saved, *, recorded):
    """Count unchanged totals, ignoring retries. Bound by this grant's pages.

    The current result is already in history for the dashboard but is still
    reserved during _finish. Older grants only supply the starting baseline.
    """
    if not pages:
        return 0
    return db.execute(
        """SELECT coalesce(min(n) FILTER (WHERE saved<>%s)-1,
                         CASE WHEN %s=0 THEN %s ELSE count(*) END) AS streak
           FROM (SELECT saved,row_number() OVER (ORDER BY seq DESC) AS n
                 FROM (SELECT seq,saved FROM private_fx_requests
                       WHERE job_id=%s AND result IN ('ok','empty')
                       ORDER BY seq DESC LIMIT %s OFFSET %s) recent) totals""",
        (saved, saved, pages, job_id, pages, int(recorded)),
    ).fetchone()["streak"]


def dashboard(db, *, defer_totals=False):
    items = list_targets(db)
    info = _budget(db, session_tag())
    runs = {
        str(r["job_id"]): r
        for r in db.execute(
            """
        SELECT job_id,run_id::text AS "runId",state,requests,pages,retries,due_at AS "nextAt",message,
           include_reposts AS "includeReposts",
           CASE WHEN alternate_profile THEN 'profile_result' ELSE listing END AS listing,rechecking,
           recovery_round AS "recoveryRound",
           (kind='timeline' AND CASE WHEN state='done'
                THEN listing NOT IN ('replies','profile_replies')
                ELSE state='failed' OR fallback_listing IS NOT NULL OR recovery_round>0 OR empty_rounds>0 END) AS partial
        FROM private_fx_runs
        WHERE job_id=ANY(%s::bigint[]) OR state IN ('running','queued','waiting')
    """,
            ([int(t["id"]) for t in items],),
        )
    }
    info["activeId"] = next(
        (jid for jid, r in runs.items() if r["state"] in ("running", "queued", "waiting")), None
    )
    for r in runs.values():
        r.pop("job_id")
        if r["nextAt"]:
            r["nextAt"] = r["nextAt"].isoformat()
    if not items:
        return {**info, "targets": []}
    # The collapsed filter only shows access and session state. Count a
    # running timeline even there: no_growth_pages needs an exact total.
    deferred = [
        defer_totals and t["kind"] == "timeline"
        and runs.get(t["id"], {}).get("state") not in ("queued", "running", "waiting", "retry")
        for t in items
    ]
    last = {
        str(r["job_id"]): r
        for r in db.execute(
            f"""SELECT j.job_id,req.started_at,req.result,p.author_uid,p.kind,p.subject,
           {private_reposts.PENDING} AS "repostsToRepair",
           nullif(p.cursor,'') IS NOT NULL AS more,
           req.started_at<clock_timestamp()-interval '2 minutes' AS expired,
           CASE WHEN NOT j.deferred THEN
             (SELECT count(*) FROM private_fx_items i JOIN posts USING(post_id)
              WHERE i.job_id=j.job_id AND NOT is_stub)
             + (SELECT count(*) FROM private_fx_reposts r WHERE r.job_id=j.job_id)
           END AS saved,
           CASE WHEN NOT j.deferred THEN
             (SELECT count(DISTINCT i.post_id) FROM private_fx_items i
              JOIN post_relations rel ON rel.source_post_id=i.post_id AND rel.relation_type='reply_to'
              WHERE i.job_id=j.job_id)
           END AS "savedReplies"
           FROM unnest(%s::bigint[], %s::boolean[]) AS j(job_id,deferred)
           LEFT JOIN LATERAL (
             SELECT started_at,result FROM private_fx_requests q
             WHERE q.job_id=j.job_id ORDER BY seq DESC LIMIT 1
           ) req ON true
           LEFT JOIN private_fx_progress p ON p.job_id=j.job_id
           WHERE req.started_at IS NOT NULL OR p.job_id IS NOT NULL""",
            ([int(t["id"]) for t in items], deferred),
        )
    }
    bound = _bound_handles(
        db, [t["target"].lower() for t in items if t["kind"] == "timeline" and not t["uid"]]
    )
    # A successful binding can precede the first post. Resolve by stable UID
    # only, so a recycled handle cannot inherit a previous author's avatar.
    uids = {last.get(t["id"], {}).get("author_uid") or t["uid"] for t in items} - {None}
    authors = (
        {
            a["id"]: a
            for a in db.execute(
                """
            SELECT a.id,a.handle,coalesce(a.name,a.handle,a.id) AS name,a.profile,
                   profile_media(a.id,'avatar') AS avatar,
                   EXISTS(SELECT FROM protected_authors p WHERE p.user_id=a.id) AS protected
              FROM current_authors a WHERE a.id=ANY(%s)""",
                (list(uids),),
            )
        }
        if uids
        else {}
    )
    visible = []
    for t in items:
        row = last.get(t["id"], {})
        uid = row.get("author_uid")
        if uid and (
            row["kind"] != t["kind"]
            or row["subject"] != t["target"]
            or (t["uid"] and uid != t["uid"])
        ):
            continue
        result = row.get("result")
        if result == "running" and row["expired"]:
            result = "failed"
        action = _action(t, uid or t["uid"], row.get("more"))
        run = runs.get(t["id"])
        if (run and run["state"] == "done" and run["listing"] in ("articles", "profile_articles")
                and capture_plan.article_only(t.get("capturePolicy", {}))):
            run["partial"] = False
        policy = t.get("capturePolicy", {})
        if run and t["kind"] == "timeline" and run["state"] in ("queued", "waiting", "running"):
            run["noGrowthPages"] = no_growth_pages(
                db, int(t["id"]), run["pages"], row.get("saved", 0), recorded=True
            )
        author = authors.get(uid or t["uid"])
        if (
            author
            and t["kind"] == "timeline"
            and (author["handle"] or "").lower() != t["target"].lower()
        ):
            author = None
        visible.append(
            {k: v for k, v in t.items() if k != "uid"}
            | {
                "run": run,
                "includeReposts": t["kind"] == "timeline"
                and policy.get("repost", True)
                and runs.get(t["id"], {}).get("includeReposts", False),
                "canRetryPublic": (
                    t["reason"] == "sources_forbidden"
                    and not uid
                    and result != "running"
                    and runs.get(t["id"], {}).get("state") not in ("running", "queued", "waiting", "retry")
                ),
                "lastResult": result,
                "lastAt": row["started_at"].isoformat() if row.get("started_at") else None,
                "authorId": author["id"] if author else uid or t["uid"],
                "author": author,
                "postId": t["target"] if t["kind"] == "status" and row.get("saved") else None,
                "saved": row.get("saved", 0),
                "repostsToRepair": row.get("repostsToRepair", 0),
                "savedReplies": row.get("savedReplies", 0),
                "action": action,
                "freeBinding": action == "profile" and t["target"].lower() not in bound,
            }
        )
    return {**info, "targets": visible}


def _body():
    if not request.headers.get("Origin") or request.headers["Origin"] != request.host_url.rstrip(
        "/"
    ):
        raise Refused("请从本站管理页操作。", 403)
    if request.args or not request.content_length or request.content_length > 1024:
        raise Refused("请求格式错误。", 400)
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise Refused("请求格式错误。", 400)
    return data


def _validate_request(data, *, grant=False):
    fields = {"id", "action", "confirm"}
    if grant and isinstance(data, dict) and "includeReposts" in data:
        if type(data["includeReposts"]) is not bool or data.get("action") == "status":
            raise Refused("仅账号查询可选择是否包含转帖。", 400)
        fields.add("includeReposts")
    if isinstance(data, dict) and isinstance(data.get("reviewedAt"), str):
        fields.add("reviewedAt")
    if (
        isinstance(data, dict)
        and data.get("action") == "profile"
        and data.get("freeBinding") is True
    ):
        fields.add("freeBinding")
    if not isinstance(data, dict) or set(data) != fields or not isinstance(data.get("id"), str):
        raise Refused("仅允许选择已标记的任务。", 400)
    if data["confirm"] is not True:
        raise Refused("请先确认本次手动查询。", 400)


def require_admin(db):
    """Recheck the active site administrator under the write transaction."""
    actor = site_auth.current_user()
    if not actor:
        raise Refused("请先登录。", 401)
    if denied := site_auth.lock_admin(db, actor):
        raise Refused(denied[0]["error"], denied[1])
    return actor["id"]


def check_authority(db, actor_id):
    # Older runs carry an explicit job grant but predate site accounts.
    if actor_id is not None and not db.execute(
        "SELECT 1 FROM site_users WHERE id=%s AND role='admin' FOR SHARE", (actor_id,)
    ).fetchone():
        raise Refused("原授权账号已无管理员权限，请重新确认。", 403)


def _eligible(db, jid):
    target = lookup(db, jid)
    if not target:
        raise Refused("任务已变更、停用或移除，请刷新后查看。", 404)
    return target


@contextmanager
def _exclusive():
    # Keep a local cross-process lock over the actual request, even if a
    # database connection is recycled or a response exceeds the interval.
    try:
        secure(STATE, True)
        descriptor = os.open(STATE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError:
        raise Refused("本机私有 FxEmbed 未就绪。", 503) from None
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Refused("已有个人会话查询，请等待完成。", 429, math.ceil(interval())) from None
        yield
    finally:
        os.close(descriptor)


def _check_review(target, reviewed_at):
    expected = target["observedAt"] if target["reason"] == "sources_forbidden" else None
    if reviewed_at != expected:
        raise Refused("公开查询结果已变化，请刷新后核对本次结果。")


def authorize_page(db, data, *, auto=False, preview=False):
    """With the session and ingest locks held, validate one page before reserving it."""
    target = _eligible(db, data["id"])
    if "includeReposts" in data and target["kind"] != "timeline":
        raise Refused("仅账号查询可选择是否包含转帖。", 400)
    include_reposts = data.get("includeReposts", False)
    if target["kind"] == "timeline":
        policy = target.get("capturePolicy", {})
        if include_reposts and not policy.get("repost", True) and not auto:
            raise Refused("该账号的抓取设置已关闭转帖，请取消包含转帖后再确认。")
        if not any(capture_plan.enabled(policy, k) and (k != "repost" or include_reposts) for k in capture_plan.KINDS):
            raise Refused("当前抓取设置与本轮授权没有共同的帖子类型。请调整设置后重新确认。")
    # A refreshed public review of the same job must not inherit an older
    # confirmation. Background pages already revalidate the stored observed_at.
    if not auto:
        _check_review(target, data.get("reviewedAt"))
    tag = session_tag()
    if not tag:
        raise Refused("本机私有 FxEmbed 未就绪。", 503)
    snap = _progress(db, target, include_reposts=include_reposts)
    action = _action(target, snap["uid"], snap["cursor"]) if auto else data["action"]
    if snap["includeReposts"] != include_reposts:
        if not preview:
            raise Refused("查询范围已变化，请从需登录列表重新确认。")
        # Validate the step shown to the administrator, then resolve the
        # destination mode's own cursor. A refused grant rolls back the swap.
        _payload(target, snap, action)
        _switch_mode(db, target, include_reposts)
        snap = _progress(db, target, include_reposts=include_reposts)
        action = _action(target, snap["uid"], snap["cursor"])
    # Preview also precedes a resumed grant. Park a newly disabled
    # operation before validating the reservation, just as for a single read.
    if target["kind"] == "timeline" and not auto:
        from . import private_routing
        allowed = private_routing.listings(policy)
        if snap["listing"] not in allowed:
            _payload(target, snap, action)
            private_routing._select(db, target["id"], allowed[0])
            snap = _progress(db, target, include_reposts=include_reposts)
            action = _action(target, snap["uid"], snap["cursor"])
    payload = _payload(target, snap, action)
    return _charge(db, data, target, tag, payload, auto=auto, preview=preview)


def _charge(db, data, target, tag, payload, *, auto=False, preview=False):
    _reader(payload)
    binding = None
    if payload["kind"] == "profile" and not payload["target"].startswith("id:"):
        name = payload["target"].lower()
        if name not in _bound_handles(db, [name]):
            binding = name
        elif data.get("freeBinding"):
            raise Refused("该账号已使用首次免计验证，请刷新后重新确认。")
    info = _budget(db, tag)
    blocked = info["bindingBlocked" if binding else "blocked"]
    if blocked == "session":
        raise Refused("会话已失效。请在本机更新凭据并重新加密。")
    if (auto or preview) and not binding and info["quotaAt"]:
        until = datetime.fromisoformat(info["quotaAt"])
        seconds = max(1, math.ceil((until - datetime.now(until.tzinfo)).total_seconds()))
        raise Refused(QUOTA_MESSAGE, 429, seconds, reason="quota", until=until)
    if (auto or preview) and blocked == "interval":
        return (
            None,
            target,
            tag,
            payload,
            datetime.fromisoformat(info["bindingNextAt" if binding else "nextAt"]),
        )
    if blocked:
        until = datetime.fromisoformat(info["bindingNextAt" if binding else "nextAt"])
        seconds = max(1, math.ceil((until - datetime.now(until.tzinfo)).total_seconds()))
        raise Refused(
            "仍在等待恢复或本期额度已用完，未发送请求。", 429, seconds, reason=blocked, until=until
        )
    if preview:
        return None, target, tag, payload, None
    seq = db.execute(
        """INSERT INTO private_fx_requests(job_id,session_tag,binding_handle)
           VALUES (%s,%s,%s) RETURNING seq""",
        (int(target["id"]), tag, binding),
    ).fetchone()["seq"]
    # The budget belongs to the session. A sleeping grant must not miss a
    # short exhausted window and silently restart when its retry becomes due.
    if not binding and (
        info["minuteUsed"] + 1 >= info["minuteLimit"]
        or info["hourlyUsed"] + 1 >= info["hourlyLimit"]
        or info["used"] + 1 >= info["limit"]
    ):
        until = _budget(db, tag)["quotaAt"]
        if until:
            db.execute(
                """UPDATE private_fx_runs SET state='quota',due_at=%s,message=%s,
                   changed_at=clock_timestamp() WHERE state='retry' AND job_id<>%s""",
                (until, QUOTA_MESSAGE, int(target["id"])),
            )
    return seq, target, tag, payload, None


def _require_idle(db, job_id):
    if db.execute(
        """SELECT 1 FROM private_fx_runs WHERE state IN ('queued','waiting','running')
            OR (state='retry' AND job_id::text=%s)""",
        (job_id,),
    ).fetchone():
        raise Refused("已有账号正在归档，请等待完成。")


def _reserve(data):
    # The legacy single-page endpoint may not interleave with an authorized run.
    with connect() as db:
        db.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
        actor_id = require_admin(db)
        guard(db)
        _require_idle(db, data["id"])
        seq, target, tag, payload, _ = authorize_page(db, data)
    return seq, target, tag, payload, actor_id


MESSAGES = {
    "denied": "当前账号无查看权限或需要安全验证，已停止查询。",
    "session": "会话已失效，请在本机更新后重新加密。",
    "missing": "未能读取该目标，原存档不变。",
    "rate": "个人会话受到限流，已暂停后续查询。",
    "mismatch": "无法确认目标或作者身份，未保存。",
    "failed": "此次查询失败，未重试，原存档不变。",
}


def write_response(save):
    """Retry only known rolled-back transactions, never the upstream read."""
    started = time.monotonic()
    for attempt in range(3):
        try:
            with connect() as db:
                return save(db)
        except (LockNotAvailable, DeadlockDetected, SerializationFailure):
            if attempt == 2 or time.monotonic() - started >= 25:
                raise
            supervisor.pulse()
            time.sleep(0.2 * (attempt + 1))


def _finish(
    seq, target, tag, payload, data, *, actor_id, include_reposts=False, on_success=None, manual=None
):
    code = data.get("code")
    result = {401: "session", 403: "denied", 404: "missing", 410: "missing", 429: "rate"}.get(
        code, "failed"
    )
    if code not in (200, 401, 403) and rate_limited(data.get("reason")):
        result = "rate"
    delay = data.get("retryAfter")
    delay = min(delay, 2147483647) if type(delay) is int and delay > 0 else 0
    if not delay and (result == "rate" or (code == 403 and data.get("reason") != "protected")):
        delay = 86400
    # Persist any provider pause before doing fallible archive writes. A crash
    # leaves the reservation charged and cannot erase an observed rate limit.
    if code != 200 or delay:
        with connect() as db:
            db.execute(
                """UPDATE private_fx_requests SET
              result=CASE WHEN %s THEN result ELSE %s END,
              finished_at=CASE WHEN %s THEN NULL ELSE clock_timestamp() END,
              pause_until=CASE WHEN %s>0 THEN clock_timestamp()+make_interval(secs=>%s) END
              WHERE seq=%s""",
                (code == 200, result, code == 200, delay, delay, seq),
            )
    if code != 200:
        raise Refused(MESSAGES[result], 429 if result == "rate" else 409, delay)

    def save(db):
        if manual:
            # A new grant can be approved while the subprocess is running.
            # Acquire locks in /run order before accepting any stale page.
            db.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))
            if require_admin(db) != actor_id:
                raise Refused("查询期间登录账号已变化，本页未保存。", 403)
            _require_idle(db, target["id"])
        guard(db)
        if not manual:
            check_authority(db, actor_id)
        # Changing content filters in flight does not change the subject.
        # _archive intersects the dispatch and save policies.
        def identity(item):
            return {k: v for k, v in item.items() if k != "capturePolicy"}

        current = lookup(db, target["id"])
        if not current or identity(current) != identity(target):
            raise Refused("查询期间目标账号或任务已变化。本页未保存，请刷新进度再确认。")
        if tag != session_tag():
            raise Refused("查询期间个人会话已变化。本页未保存，请重新确认。")
        snap = _progress(db, target, include_reposts=include_reposts)
        if manual:
            if manual.payload(target, snap) != payload:
                raise Refused(MESSAGES["mismatch"])
            snap["includeReposts"] = manual.section == "reposts"
            previous = manual.events(db, snap["uid"], data)
        elif snap["includeReposts"] != include_reposts:
            raise Refused("归档范围已变化。本页未保存，请刷新进度再确认。")
        elif _payload(target, snap, _action(target, snap["uid"], snap["cursor"])) != payload:
            raise Refused("查询期间分页断点已更新。已保留新进度，请刷新后核对。")
        policy = current.get("capturePolicy", {})
        result, uid, count, more = _archive(
            db, target, snap, payload, data, current_policy=policy, manual=manual
        )
        if manual:
            more = False
        if not manual and snap["new"] and include_reposts and uid:
            db.execute(
                "UPDATE private_fx_progress SET include_reposts=true WHERE job_id=%s",
                (target["id"],),
            )
        if on_success:
            on_success(db, uid, count, more, policy)
        db.execute(
            """UPDATE private_fx_requests SET result=%s,finished_at=clock_timestamp(),
                saved=%s,identified=%s,has_more=%s WHERE seq=%s""",
            (result, count, bool(uid), more, seq),
        )
        if manual:
            # History keeps the cumulative total for no_growth_pages. Report
            # only changes from this response to the interactive caller.
            count = 1 if manual.section == "profile" else len(manual.events(db, uid, data) - previous)
        return result, uid, count, more

    try:
        result, uid, count, more = write_response(save)
    except Exception as exc:
        with connect() as db:
            db.execute(
                """UPDATE private_fx_requests SET result=%s,finished_at=clock_timestamp()
                          WHERE seq=%s AND result='running'""",
                ("mismatch" if isinstance(exc, Refused) else "failed", seq),
            )
        raise
    return {
        "authorId": uid,
        "postId": target["target"] if target["kind"] == "status" and count else None,
        "action": "next" if payload.get("cursor") else payload["kind"],
        "more": more,
        "saved": count,
        "result": result,
    }


@private_fx.errorhandler(Refused)
def refused(exc):
    response = jsonify(error=str(exc))
    if exc.seconds:
        response.headers["Retry-After"] = str(exc.seconds)
    return response, exc.code


@private_fx.post("/query")
def query():
    data = _body()
    _validate_request(data)
    return _read_once(lambda: _reserve(data))


def _read_once(reserve, *, manual=None):
    try:
        with _exclusive():
            seq, target, tag, payload, actor_id = reserve()
            try:
                response = read_granted(seq, tag, payload)
            except Exception:
                response = {"code": 502}
            return _finish(seq, target, tag, payload, response, actor_id=actor_id, manual=manual)
    except Refused:
        raise
    except Exception:
        raise Refused("本机查询暂不可用，未自动重试。", 503) from None


if __name__ == "__main__":
    import sys

    if sys.argv[1:] == ["disable"]:
        (STATE / "enabled").unlink(missing_ok=True)
        print("已关闭手动查询，原有归档保留。")
    elif sys.argv[1:] == ["enable"]:
        if launch() != {"code": 200, "ok": True}:
            raise SystemExit("私有 FxEmbed 离线验证未通过。")
        initialize()
        marker = STATE / "enabled"
        if not marker.exists():
            marker.touch(mode=0o600, exist_ok=False)
        secure(marker)
        print("已启用手动查询，请使用站内管理员账号授权。")
    else:
        raise SystemExit("用法为 python -m worker.private_fx enable 或 disable")

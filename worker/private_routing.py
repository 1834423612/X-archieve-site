"""Persist scoped FxEmbed handoffs. No route selection performs an HTTP request."""

from psycopg.types.json import Jsonb

from . import private_fx as fx
from .ingest import guard
from .source_policy import ROUTE_FAMILY, status_routes, timeline_routes

LISTINGS = timeline_routes(private=True)
SINGLE = status_routes(private=True)
REPLIES = tuple(key for key in LISTINGS if ROUTE_FAMILY[key] == "replies")
LABELS = {
    "replies": "含回复时间线",
    "profile_replies": "备用含回复时间线",
    "statuses": "普通帖子列表",
    "profile_statuses": "备用帖子列表",
    "media": "媒体列表",
    "articles": "文章列表",
    "profile_articles": "备用文章列表",
    "status": "单帖",
    "by_id": "备用单帖",
    "by_rest_ids": "单帖查询（三）",
    "by_ids": "单帖查询（四）",
}


def _select(db, jid, listing):
    """Cursors are opaque and cannot be sent to another operation."""
    prior = db.execute(
        """SELECT listing,cursor,seen,parked FROM private_fx_progress
           WHERE job_id=%s AND kind='timeline' FOR UPDATE""",
        (jid,),
    ).fetchone()
    if not prior or prior["listing"] == listing:
        return
    parked = prior["parked"]
    if prior["cursor"]:
        parked[prior["listing"]] = {"cursor": prior["cursor"], "seen": prior["seen"]}
    else:
        parked.pop(prior["listing"], None)
    resume = parked.pop(listing, {})
    db.execute(
        "UPDATE private_fx_progress SET listing=%s,cursor=%s,seen=%s,parked=%s WHERE job_id=%s",
        (listing, resume.get("cursor"), resume.get("seen", []), Jsonb(parked), jid),
    )


def begin(db, target, tag, payload):
    jid = int(target["id"])
    single = target["kind"] == "status"
    first = SINGLE[0] if single else LISTINGS[0]
    previous = db.execute(
        """SELECT listing,state,rechecking,fallback_listing,alternate_profile FROM private_fx_runs
           WHERE job_id=%s AND kind=%s AND subject=%s AND session_tag=%s AND observed_at=%s""",
        (jid, target["kind"], target["target"], tag, target["observedAt"]),
    ).fetchone()
    if previous and previous["state"] == "quota":
        return (
            previous["listing"],
            previous["rechecking"],
            previous["fallback_listing"],
            previous["alternate_profile"],
        )
    if not single:
        if payload.get("cursor"):
            row = db.execute(
                "SELECT listing FROM private_fx_progress WHERE job_id=%s", (jid,)
            ).fetchone()
            if row["listing"] in REPLIES:
                first = row["listing"]
        _select(db, jid, first)
    return first, False, None, False


def transition(db, run, *, accepted=False, complete=False, blank=False):
    """Move forward, or make one delayed reply pass after a narrower scan.

    Called in the archive transaction on success or after the failed request
    was charged. The version check owns both the run and its active cursor.
    """
    guard(db)
    single = run["kind"] == "status"
    current = run["listing"]
    check = run["rechecking"]
    routes = SINGLE if single else REPLIES if check else LISTINGS
    index = routes.index(current)
    dest = routes[index + 1] if index + 1 < len(routes) else None
    fallback = run["fallback_listing"]
    if complete:
        # A media page can still be supplemented by long-form posts.
        fallback = fallback or current
        if ROUTE_FAMILY[current] != "media":
            dest = None
    state = "waiting"
    delay = fx.INTERVAL
    retries = 0
    if dest:
        message = f"下一步查询{LABELS[dest]}。"
    elif fallback and not check:
        dest, check, state, delay = REPLIES[0], True, "retry", 300
        message = "已保存可见内容，5 分钟后自动复查本人回复。"
    elif fallback:
        dest, state = fallback, "done"
        message = "本轮仅能核对帖子，两个含回复接口均未能完成，部分本人回复可能缺失。"
        if ROUTE_FAMILY[fallback] in ("media", "articles"):
            message = "仅补查到媒体或文章，普通帖子和本人回复仍可能缺失。"
    elif blank:
        dest, state = routes[0], "done"
        message = "可用列表未返回可核对的帖子，无法确认本人回复是否齐全。"
    else:
        # Avoid tightly looping a failed set. One round spends at most one
        # reservation per operation, even if all operations fail immediately.
        dest, state, delay = routes[0], "retry", 900
        retries = run["retries"] + 1
        message = "当前可用接口均未能返回数据，保留各自的断点，稍后再试。"
    quota = None
    if state != "done":
        quota = fx._budget(db, run["session_tag"])["quotaAt"]
        if quota:
            state, message = "quota", fx.QUOTA_MESSAGE
    if not db.execute(
        """UPDATE private_fx_runs SET listing=%s,state=%s,rechecking=%s,fallback_listing=%s,
               pages=pages+%s,page_tag=NULL,repeats=0,retries=%s,message=%s,
               changed_at=clock_timestamp(),due_at=CASE WHEN %s='done' THEN NULL
               ELSE coalesce(%s::timestamptz,clock_timestamp()+make_interval(secs=>%s)) END
           WHERE run_id=%s AND state='running' AND changed_at=%s RETURNING run_id""",
        (
            dest,
            state,
            check,
            fallback,
            int(accepted),
            retries,
            message,
            state,
            quota,
            delay,
            run["run_id"],
            run["changed_at"],
        ),
    ).fetchone():
        raise fx.Refused("本次授权已停止。")
    if not single:
        _select(db, run["job_id"], dest)

"""Persist scoped FxEmbed handoffs. No route selection performs an HTTP request."""

from psycopg.types.json import Jsonb

from . import private_fx as fx
from .ingest import guard
from .source_policy import (
    ROUTE_FAMILY,
    private_retry_stop,
    status_routes,
    timeline_routes,
)

LISTINGS = timeline_routes(private=True)
SINGLE = status_routes(private=True)
REPLIES = tuple(key for key in LISTINGS if ROUTE_FAMILY[key] == "replies")
WITH_POSTS = tuple(key for key in LISTINGS if ROUTE_FAMILY[key] in ("replies", "statuses"))
RECOVERY_DELAYS = (300, 900, 3600, 21600)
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
        """SELECT listing,cursor,seen,parked,has_posts FROM private_fx_progress
           WHERE job_id=%s AND kind='timeline' FOR UPDATE""",
        (jid,),
    ).fetchone()
    if not prior or prior["listing"] == listing:
        return
    parked = prior["parked"]
    if prior["cursor"]:
        parked[prior["listing"]] = {
            "cursor": prior["cursor"],
            "seen": prior["seen"],
            "hasPosts": prior["has_posts"],
        }
    else:
        parked.pop(prior["listing"], None)
    resume = parked.pop(listing, {})
    db.execute(
        """UPDATE private_fx_progress SET listing=%s,cursor=%s,seen=%s,parked=%s,
            has_posts=%s WHERE job_id=%s""",
        (
            listing,
            resume.get("cursor"),
            resume.get("seen", []),
            Jsonb(parked),
            resume.get("hasPosts", False),
            jid,
        ),
    )


def begin(db, target, tag, payload):
    jid = int(target["id"])
    single = target["kind"] == "status"
    first = SINGLE[0] if single else LISTINGS[0]
    previous = db.execute(
        """SELECT listing,state,rechecking,fallback_listing,alternate_profile,
                  recovery_round,empty_rounds,round_empty FROM private_fx_runs
           WHERE job_id=%s AND kind=%s AND subject=%s AND session_tag=%s AND observed_at=%s""",
        (jid, target["kind"], target["target"], tag, target["observedAt"]),
    ).fetchone()
    if previous and previous["state"] == "quota":
        return (
            previous["listing"],
            previous["rechecking"],
            previous["fallback_listing"],
            previous["alternate_profile"],
            previous["recovery_round"],
            previous["empty_rounds"],
            previous["round_empty"],
        )
    if not single:
        if payload.get("cursor"):
            row = db.execute(
                "SELECT listing FROM private_fx_progress WHERE job_id=%s", (jid,)
            ).fetchone()
            if row["listing"] in REPLIES:
                first = row["listing"]
        _select(db, jid, first)
    return first, False, None, False, 0, 0, True


def transition(db, run, *, accepted=False, complete=False, blank=False, retry_after=0):
    """Advance within an authorized scan, revisiting only missing coverage.

    Called in the archive transaction on success or after the failed request
    was charged. The version check owns both the run and its active cursor.
    """
    guard(db)
    single = run["kind"] == "status"
    current = run["listing"]
    check = run["rechecking"]
    fallback = run["fallback_listing"]
    if single:
        routes = SINGLE
    elif not check:
        routes = LISTINGS
    elif ROUTE_FAMILY.get(fallback) == "statuses":
        routes = REPLIES
    else:
        # Media and articles still leave text-only posts unaccounted for.
        routes = WITH_POSTS
    index = routes.index(current)
    dest = routes[index + 1] if index + 1 < len(routes) else None
    if complete:
        # Ordinary posts replace media-only coverage; articles supplement it.
        if not fallback or ROUTE_FAMILY[current] == "statuses":
            fallback = current
        if ROUTE_FAMILY[current] != "media":
            dest = None
    state = "waiting"
    delay = fx.INTERVAL
    retries = 0
    recovery = run["recovery_round"]
    empty_rounds = run["empty_rounds"]
    empty = run["round_empty"] and blank
    if dest:
        message = f"下一步查询{LABELS[dest]}。"
    elif fallback:
        dest, check, state = REPLIES[0], True, "retry"
        gap = "本人回复" if ROUTE_FAMILY[fallback] == "statuses" else "普通帖子和本人回复"
        delay = RECOVERY_DELAYS[min(recovery, len(RECOVERY_DELAYS) - 1)]
        recovery += 1
        empty_rounds = empty_rounds + 1 if empty else 0
        empty = True
        message = f"已保存可见内容，稍后自动补查{gap}。"
        if empty_rounds >= 3:
            state = "failed"
            message = f"补查列表连续三轮都为空，已暂停。{gap}仍未核对完整。"
    elif empty:
        dest, state = routes[0], "failed"
        empty_rounds += 1
        message = "各列表均未返回可核对的帖子。已暂停，稍后可手动重试。"
    else:
        # Avoid tightly looping a failed set. One round spends at most one
        # reservation per operation, even if all operations fail immediately.
        dest, state = routes[0], "retry"
        delay = RECOVERY_DELAYS[min(recovery + 1, len(RECOVERY_DELAYS) - 1)]
        recovery += 1
        empty = True
        retries = run["retries"] + 1
        message = "当前可用接口均未能返回数据，保留各自的断点，稍后再试。"
    if state == "retry" and (stop := private_retry_stop(next_round=recovery)):
        state, message = "failed", stop
        recovery = run["recovery_round"]  # No new round was actually scheduled.
    quota = None
    if state != "failed":
        if retry_after:
            state = "retry"
            delay = max(fx.INTERVAL, min(retry_after, 2147483647))
            message = "已保存进度，等待来源解除限流后继续补查。"
        quota = fx._budget(db, run["session_tag"])["quotaAt"]
        if quota:
            state, message = "quota", fx.QUOTA_MESSAGE
    if not db.execute(
        """UPDATE private_fx_runs SET listing=%s,state=%s,rechecking=%s,fallback_listing=%s,
               pages=pages+%s,page_tag=NULL,repeats=0,retries=%s,message=%s,
               recovery_round=%s,empty_rounds=%s,round_empty=%s,
               changed_at=clock_timestamp(),due_at=CASE WHEN %s='failed' THEN NULL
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
            recovery,
            empty_rounds,
            empty,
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

"""Persist scoped FxEmbed handoffs. No route selection performs an HTTP request."""

from psycopg.types.json import Jsonb

from . import capture_plan, private_reposts, source_registry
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


def empty_profile(user):
    # FxEmbed v2 passes through statuses; the older converter used tweets.
    # Absent counts, False and a zero media count are not post counts.
    counts = [user[key] for key in ("statuses", "tweets", "statuses_count") if key in user]
    return (
        bool(counts)
        and all(type(value) is int and value == 0 for value in counts)
        and not user.get("pinned_tweet_ids_str")
        and not user.get("media_count")
    )


PARTIAL_END = "本轮已结束。已保留可见内容，其他列表未返回更多可归档的帖子，可手动复查。"


def recover_missing_cursor(db, run):
    """Park an unusable continuation once per listing and grant, preserving the deadline."""
    if (
        run["kind"] != "timeline"
        or run["state"] != "retry"
        or run["retries"] < 2
        or run["requests"] < 2
    ):
        return
    row = db.execute(
        """SELECT cursor,parked FROM private_fx_progress
           WHERE job_id=%s AND author_uid=%s AND subject=%s AND listing=%s
             AND include_reposts=%s AND cursor IS NOT NULL FOR UPDATE""",
        (run["job_id"], run["target_uid"], run["subject"], run["listing"], run["include_reposts"]),
    ).fetchone()
    if not row:
        return
    # The first 404 on a page may be transient. A 403, a rate limit, an
    # unconfirmed request or a different session must never trigger a rewind.
    repeated = db.execute(
        """SELECT count(*)=2 AND bool_and(session_tag=%s AND result='missing'
                      AND finished_at IS NOT NULL AND pause_until IS NULL) AS missing
           FROM (SELECT * FROM private_fx_requests WHERE job_id=%s ORDER BY seq DESC LIMIT 2) q""",
        (run["session_tag"], run["job_id"]),
    ).fetchone()
    if not repeated["missing"]:
        return
    key = "expired:" + run["listing"]
    if row["parked"].get(key, {}).get("run") == run["run_id"]:
        raise fx.Refused("从首页恢复后，来源仍无法读取后续页。本轮已停止，已保留归档和断点。")
    # The previous token never crosses into another listing or capture mode.
    db.execute(
        """UPDATE private_fx_progress SET
               parked=parked||jsonb_build_object(%s::text,jsonb_build_object(
                   'cursor',cursor,'seen',seen,'hasPosts',has_posts,'run',%s::bigint)),
               cursor=NULL,seen='{}',has_posts=false WHERE job_id=%s""",
        (key, run["run_id"], run["job_id"]),
    )
    db.execute(
        """UPDATE private_fx_runs SET repeats=0,retries=0,page_tag=NULL,
               message='连续两次找不到后续页，已保留旧断点。下次从此列表首页重新定位，已有内容会去重。'
           WHERE run_id=%s""",
        (run["run_id"],),
    )
    run.update(repeats=0, retries=0, page_tag=None)


def finish_idle_partial(db, run):
    """End a pending scan with no usable text heads, without another probe."""
    legacy = run["empty_families"] is None
    if not (
        run["state"] == "retry"
        and run["rechecking"] and run["fallback_listing"] and run["listing"] == REPLIES[0]
    ):
        return False
    # A previous empty round already verified all missing routes. Otherwise
    # the very first pass checks two reply and two text routes before media.
    # Three empty heads among those four necessarily cover both families.
    if not (legacy and run["empty_rounds"]):
        if run["fallback_listing"] != "media" or run["recovery_round"] != 1:
            return False
        # saved is the cumulative size of the archive, not a page delta.
        # A filtered/unreadable head can also record 'empty'. Leave the
        # result partial and retain all progress for manual inspection.
        evidence = db.execute(
            """WITH recent AS (
                 SELECT seq,result,has_more,session_tag FROM private_fx_requests
                 WHERE job_id=%s ORDER BY seq DESC LIMIT %s
               ), heads AS (SELECT * FROM recent ORDER BY seq LIMIT 4)
               SELECT count(*)=4 AND bool_and(session_tag=%s AND NOT has_more
                                              AND result IN ('missing','empty'))
                   AND count(*) FILTER (WHERE result='empty')>=3 AS verified FROM heads""",
            (run["job_id"], run["requests"], run["session_tag"]),
        ).fetchone()
        if not evidence["verified"]:
            return False
    return bool(db.execute(
        """UPDATE private_fx_runs r SET state='done',listing=fallback_listing,rechecking=false,
               message=%s,due_at=NULL,changed_at=clock_timestamp()
           FROM private_fx_progress p WHERE r.run_id=%s AND r.changed_at=%s
             AND r.job_id=p.job_id AND p.cursor IS NULL
             AND NOT (p.parked ?| %s) RETURNING run_id""",
        (PARTIAL_END, run["run_id"], run["changed_at"], list(WITH_POSTS)),
    ).fetchone())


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


def listings(policy):
    source = source_registry.source("private")
    # When replies are disabled, the ordinary list is complete for this
    # grant. Do not schedule an automatic recovery for unrequested replies.
    first = capture_plan.initial_listing(policy)
    allowed = tuple(key for key in LISTINGS if source.permits(ROUTE_FAMILY[key])
                    and (first != "statuses" or key not in REPLIES)
                    and capture_plan.listing_allowed(policy, ROUTE_FAMILY[key]))
    if not allowed:
        raise fx.Refused("抓取设置与个人来源没有共同启用的列表，未发送请求。")
    return allowed


def align(db, run, policy):
    """Switch before charging the grant. Never mix a parked cursor with another route."""
    run["_capturePolicy"] = policy
    if run["kind"] != "timeline":
        return
    allowed = listings(policy)
    if run["listing"] in allowed and (not run["fallback_listing"] or run["fallback_listing"] in allowed):
        return
    dest = allowed[0]
    _select(db, run["job_id"], dest)
    run.update(listing=dest, rechecking=False, fallback_listing=None, round_empty=True,
               empty_families=[], retries=0, repeats=0, recovery_round=0, empty_rounds=0, page_tag=None)
    db.execute(
        """UPDATE private_fx_runs SET listing=%s,rechecking=false,fallback_listing=NULL,
             round_empty=true,empty_families='{}',retries=0,repeats=0,recovery_round=0,empty_rounds=0,
             page_tag=NULL WHERE run_id=%s AND changed_at=%s""",
        (dest, run["run_id"], run["changed_at"]),
    )


def begin(db, target, tag, payload, *, include_reposts=False):
    jid = int(target["id"])
    single = target["kind"] == "status"
    allowed = SINGLE if single else listings(target.get("capturePolicy", {}))
    first = allowed[0]
    previous = db.execute(
        """SELECT listing,state,include_reposts,rechecking,fallback_listing,alternate_profile,
                  recovery_round,empty_rounds,round_empty,empty_families FROM private_fx_runs
           WHERE job_id=%s AND kind=%s AND subject=%s AND session_tag=%s AND observed_at=%s""",
        (jid, target["kind"], target["target"], tag, target["observedAt"]),
    ).fetchone()
    switched = previous and previous["include_reposts"] != include_reposts
    if include_reposts and not single and REPLIES[0] in allowed and private_reposts.begin_repair(db, jid):
        # Only an explicit new grant may revisit the old pages. Retain the
        # owner's previous operation and never send its cursor to another.
        listing = db.execute(
            "SELECT listing FROM private_fx_progress WHERE job_id=%s", (jid,)
        ).fetchone()["listing"]
        if listing in allowed:
            return listing, False, None, False, 0, 0, True, []
    if (previous and not switched and previous["state"] == "quota" and previous["listing"] in allowed
            and (not previous["fallback_listing"] or previous["fallback_listing"] in allowed)):
        return (
            previous["listing"],
            previous["rechecking"],
            previous["fallback_listing"],
            previous["alternate_profile"],
            previous["recovery_round"],
            previous["empty_rounds"],
            previous["round_empty"],
            previous["empty_families"] or [],
        )
    if not single:
        if payload.get("cursor"):
            row = db.execute(
                "SELECT listing FROM private_fx_progress WHERE job_id=%s", (jid,)
            ).fetchone()
            if row["listing"] in allowed and (switched or row["listing"] in REPLIES or REPLIES[0] not in allowed):
                first = row["listing"]
        _select(db, jid, first)
    return first, False, None, False, 0, 0, True, []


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
    allowed = SINGLE if single else listings(run.get("_capturePolicy", {}))
    if single or not check:
        routes = allowed
    elif ROUTE_FAMILY.get(fallback) == "statuses":
        routes = tuple(r for r in REPLIES if r in allowed)
    else:
        # Media and articles still leave text-only posts unaccounted for.
        routes = tuple(r for r in WITH_POSTS if r in allowed)
    index = routes.index(current)
    dest = routes[index + 1] if index + 1 < len(routes) else None
    if complete:
        # Ordinary posts replace media-only coverage; articles supplement it.
        if not fallback or ROUTE_FAMILY[current] == "statuses":
            fallback = current
        if ROUTE_FAMILY[current] != "media":
            dest = None
    state = "waiting"
    delay = fx.interval()
    retries = 0
    recovery = run["recovery_round"]
    empty_rounds = run["empty_rounds"]
    empty = run["round_empty"] and blank
    verified = set(run["empty_families"] or ())
    if blank:
        verified.add(ROUTE_FAMILY[current])
    required = {"replies"} if ROUTE_FAMILY.get(fallback) == "statuses" else {"replies", "statuses"}
    if not single:
        required &= {ROUTE_FAMILY[r] for r in allowed}
    if dest:
        message = f"下一步查询{LABELS[dest]}。"
    elif fallback and required <= verified:
        dest, check, state, message = fallback, False, "done", PARTIAL_END if required else f"{LABELS[fallback]}抓取完成。"
    elif fallback:
        dest, check, state = next(r for r in allowed if ROUTE_FAMILY[r] in required), True, "retry"
        gap = "本人回复" if ROUTE_FAMILY[fallback] == "statuses" else "普通帖子和本人回复"
        delay = RECOVERY_DELAYS[min(recovery, len(RECOVERY_DELAYS) - 1)]
        recovery += 1
        empty_rounds = empty_rounds + 1 if empty else 0
        empty = True
        message = f"已保存可见内容，稍后自动补查{gap}。"
    elif empty or (not single and verified >= {ROUTE_FAMILY[r] for r in allowed}):
        # A missing route does not invalidate its working equivalent. Only
        # end an empty scan when every family has yielded a valid blank.
        dest, state = routes[0], "done"
        empty_rounds += 1
        message = "各列表均未返回可归档的帖子，本轮结束。"
    else:
        # Avoid tightly looping a failed set. One round spends at most one
        # reservation per operation, even if all operations fail immediately.
        dest, state = routes[0], "retry"
        delay = RECOVERY_DELAYS[min(recovery + 1, len(RECOVERY_DELAYS) - 1)]
        recovery += 1
        empty = True
        # The next request is for a different route. Only the recovery
        # round counts here, never a same-page failure on the new route.
        message = "当前可用接口均未能返回数据，保留各自的断点，稍后再试。"
    if state == "retry" and (stop := private_retry_stop(next_round=recovery)):
        state, message = "failed", stop
        recovery = run["recovery_round"]  # No new round was actually scheduled.
    quota = None
    if state not in ("failed", "done"):
        if retry_after:
            state = "retry"
            delay = max(fx.interval(), min(retry_after, 2147483647))
            message = "已保存进度，等待来源解除限流后继续补查。"
        quota = fx._budget(db, run["session_tag"])["quotaAt"]
        if quota:
            state, message = "quota", fx.QUOTA_MESSAGE
    if not db.execute(
        """UPDATE private_fx_runs SET listing=%s,state=%s,rechecking=%s,fallback_listing=%s,
               pages=pages+%s,page_tag=NULL,repeats=0,retries=%s,message=%s,
               recovery_round=%s,empty_rounds=%s,round_empty=%s,empty_families=%s,
               changed_at=clock_timestamp(),due_at=CASE WHEN %s IN ('failed','done') THEN NULL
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
            sorted(verified),
            state,
            quota,
            delay,
            run["run_id"],
            run["changed_at"],
        ),
    ).fetchone():
        raise fx.Refused("本次授权已停止。")
    if not single and state != "done":
        _select(db, run["job_id"], dest)

"""A browser signs in once. A separate, explicit grant is scoped to one job."""

import hashlib
import hmac
import os
import secrets
import threading
import time

from flask import Blueprint, jsonify, request

from . import private_fx as fx
from . import private_routing as routing
from . import site_auth, supervisor
from .ingest import guard
from .source_policy import access_refused, can_switch, private_retry_stop

admin = Blueprint("fx_admin", __name__, url_prefix="/api/private-fx")
admin.register_error_handler(fx.Refused, fx.refused)
COOKIE = "xarchive_fx_admin"
PATH = "/api/private-fx"
WAKE = threading.Event()
OCCUPIED = "state IN ('queued','running','waiting')"
ACTIVE = "state IN ('queued','running','waiting','retry')"
RETRY_DELAYS = (60, 300, 900, 3600, 21600)


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _admin_digest(db, token):
    """Tie the local management cookie to one active archive login."""
    if os.getenv("ARCHIVE_REQUIRE_LOGIN", "1") == "0":
        return _digest(token)
    actor = site_auth.current_user()
    session = site_auth._cookie_digest()
    if not actor or not session:
        raise fx.Refused("请先登录备份站。", 401)
    if request.method == "POST" and (denied := site_auth.lock_admin(db, actor)):
        raise fx.Refused(denied[0]["error"], denied[1])
    # Account switches rotate the site session. Explicit job grants remain
    # independent and the worker does not need either browser credential.
    return hmac.digest(session, b"private-fx-admin\0" + token.encode(), "sha256").hex()


def _session(db):
    token = request.cookies.get(COOKIE, "")
    if len(token) != 43 or not (fx.STATE / "access-code.txt").is_file():
        return None
    return db.execute(
        """SELECT token_hash,code_tag,expires_at FROM private_fx_admin
        WHERE token_hash=%s AND origin=%s AND code_tag=%s AND expires_at>clock_timestamp()""",
        (_admin_digest(db, token), request.host_url.rstrip("/"), _digest(fx._code().decode())),
    ).fetchone()


def _identity(db):
    user = _session(db)
    if not user:
        raise fx.Refused("管理登录已过期，请重新登录。", 401)
    return user


def _view(session):
    return jsonify(
        authenticated=bool(session),
        expiresAt=session["expires_at"].isoformat() if session else None,
    )


@admin.get("/session")
def session():
    with fx.connect() as db:
        return _view(_session(db))


@admin.post("/login")
def login():
    data = fx._body()
    if set(data) != {"accessCode"}:
        raise fx.Refused("请填写管理码。", 400)
    tag = fx.verify_code(data["accessCode"])
    token = secrets.token_urlsafe(32)
    with fx.connect() as db:
        db.execute("DELETE FROM private_fx_admin WHERE expires_at<=clock_timestamp()")
        s = db.execute(
            """INSERT INTO private_fx_admin(token_hash,code_tag,origin) VALUES (%s,%s,%s)
            RETURNING expires_at""",
            (_admin_digest(db, token), tag, request.host_url.rstrip("/")),
        ).fetchone()
    response = _view(s)
    response.set_cookie(
        COOKIE,
        token,
        max_age=86400,
        httponly=True,
        secure=request.is_secure,
        samesite="Strict",
        path=PATH,
    )
    return response


def _lock(db):
    db.execute("SELECT pg_advisory_xact_lock(%s)", (fx.LOCK,))


@admin.post("/logout")
def logout():
    if fx._body():
        raise fx.Refused("请求格式错误。", 400)
    with fx.connect() as db:
        _lock(db)
        token = _admin_digest(db, request.cookies.get(COOKIE, ""))
        db.execute("DELETE FROM private_fx_admin WHERE token_hash=%s", (token,))
        db.execute(
            f"""UPDATE private_fx_runs SET state='stopped',due_at=NULL,
            message='已退出管理登录。',changed_at=clock_timestamp() WHERE owner_hash=%s AND {ACTIVE}""",
            (token,),
        )
    response = _view(None)
    response.delete_cookie(
        COOKIE, httponly=True, secure=request.is_secure, samesite="Strict", path=PATH
    )
    return response


@admin.post("/run")
def start():
    data = fx._body()
    fx._validate_request(data, login=False)
    with fx.connect() as db:
        _lock(db)
        user = _identity(db)
        if db.execute(f"SELECT 1 FROM private_fx_runs WHERE {OCCUPIED}").fetchone():
            raise fx.Refused("已有账号正在处理。")
        guard(db)
        _, target, tag, payload, due = fx.authorize_page(db, data, preview=True)
        jid = int(target["id"])
        if db.execute(
            "SELECT 1 FROM private_fx_runs WHERE job_id=%s AND state='retry'", (jid,)
        ).fetchone():
            raise fx.Refused("该任务已获授权，将自动重试。")
        route = routing.begin(db, target, tag, payload)
        db.execute("DELETE FROM private_fx_runs WHERE job_id=%s", (jid,))
        db.execute(
            """INSERT INTO private_fx_runs
            (job_id,owner_hash,code_tag,session_tag,kind,subject,target_uid,observed_at,
             state,due_at,listing,rechecking,fallback_listing,alternate_profile,recovery_round,
             empty_rounds,round_empty)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                jid,
                user["token_hash"],
                user["code_tag"],
                tag,
                target["kind"],
                target["target"],
                target["uid"],
                target["observedAt"],
                due,
                *route,
            ),
        )
    WAKE.set()
    return {"id": target["id"], "state": "queued"}, 202


@admin.post("/stop")
def stop():
    data = fx._body()
    if set(data) != {"id"} or not isinstance(data["id"], str):
        raise fx.Refused("请选择正在处理的任务。", 400)
    with fx.connect() as db:
        _lock(db)
        _identity(db)
        if not db.execute(
            f"""UPDATE private_fx_runs SET state='stopped',due_at=NULL,
            changed_at=clock_timestamp(),message='已停止，已保存的进度保留。'
            WHERE job_id::text=%s AND {ACTIVE} RETURNING job_id""",
            (data["id"],),
        ).fetchone():
            raise fx.Refused("该任务已结束。")
    WAKE.set()
    return {"id": data["id"], "state": "stopped"}


def _failed(run, message):
    with fx.connect() as db:
        db.execute(
            f"""UPDATE private_fx_runs SET state='failed',message=%s,due_at=NULL,
                  changed_at=clock_timestamp() WHERE run_id=%s AND changed_at=%s AND {ACTIVE}""",
            (message, run["run_id"], run["changed_at"]),
        )


def _quota(db, run, until):
    db.execute(
        f"""UPDATE private_fx_runs SET state='quota',message=%s,due_at=%s,
             changed_at=clock_timestamp() WHERE run_id=%s AND changed_at=%s AND {ACTIVE}""",
        (fx.QUOTA_MESSAGE, until, run["run_id"], run["changed_at"]),
    )


def _stop_if_exhausted(db, run, *, increment=False):
    failures = run["retries"] + int(increment)
    reason = private_retry_stop(failures=failures, next_round=run["recovery_round"])
    if not reason:
        return False
    db.execute(
        """UPDATE private_fx_runs SET state='failed',message=%s,retries=%s,due_at=NULL,
               changed_at=clock_timestamp() WHERE run_id=%s AND state=%s AND changed_at=%s""",
        (reason, failures, run["run_id"], run["state"], run["changed_at"]),
    )
    return True


def _retry(db, run, message, seconds=0, *, switch_profile=False):
    # An interrupted request stays charged. Only the still-current run can be
    # deferred. Neither a late failure nor a worker restart can undo a stop.
    if _stop_if_exhausted(db, run, increment=True):
        return
    quota = fx._budget(db, run["session_tag"])["quotaAt"]
    if quota:
        _quota(db, run, quota)
        return
    delay = seconds or RETRY_DELAYS[min(run["retries"], len(RETRY_DELAYS) - 1)]
    db.execute(
        """UPDATE private_fx_runs SET state='retry',message=%s,retries=retries+1,round_empty=false,
           alternate_profile=CASE WHEN %s THEN NOT alternate_profile ELSE alternate_profile END,
           due_at=clock_timestamp()+make_interval(secs=>%s),changed_at=clock_timestamp()
           WHERE run_id=%s AND state=%s AND changed_at=%s""",
        (message, switch_profile, delay, run["run_id"], run["state"], run["changed_at"]),
    )


def _advance(db, run, payload, response, uid, more):
    # This update and the shared archive commit atomically. A stop or logout
    # during the request invalidates the grant and rolls back the page.
    profile = payload["kind"] == "profile"
    timeline = payload["kind"] == "timeline"
    repeat = 0
    page_tag = None
    cycle = False
    empty = filtered = False
    skipped = None
    if timeline:
        ids = [r.get("id") for r in response["results"] if isinstance(r, dict)]
        # A guest-style timeline may emit fresh cursors long past the last
        # post. A page of filtered rows is different from a cursor-only page.
        skipped = (
            response.get("filterKind")
            if not ids and response.get("pageState") == "filtered"
            else None
        )
        if skipped == "unparsed":
            routing.transition(db, run, retry_after=response.get("retryAfter", 0))
            return
        empty = not ids and (response.get("pageState") == "empty" or skipped == "no_posts")
        filtered = not ids and not empty
        if ids:
            page_tag = _digest(str(sorted(str(i) for i in ids)))
        elif empty:
            page_tag = "empty"
        elif skipped in ("reposts", "excluded"):
            page_tag = skipped
        else:
            page_tag = "filtered"
        if run["page_tag"] == page_tag:
            repeat = run["repeats"] + 1
        bottom = (response.get("cursor") or {}).get("bottom")
        # A cycle is not evidence of a completed non-empty timeline. Retain
        # the last good input cursor, never follow a loop back to page one.
        cycle = bool(
            ids
            and not more
            and payload.get("cursor")
            and isinstance(bottom, str)
            and db.execute(
                "SELECT 1 FROM private_fx_progress WHERE job_id=%s AND %s=ANY(seen)",
                (run["job_id"], bottom),
            ).fetchone()
        )
        updated = db.execute(
            """UPDATE private_fx_progress SET listing=%s,
                has_posts=%s OR (%s AND has_posts),
                cursor=CASE WHEN %s THEN %s ELSE cursor END WHERE job_id=%s RETURNING has_posts""",
            (
                run["listing"],
                bool(ids),
                bool(payload.get("cursor")),
                cycle,
                payload.get("cursor"),
                run["job_id"],
            ),
        ).fetchone()
        has_posts = bool(updated and updated["has_posts"])
    state = "queued" if profile or (timeline and more) else "done"
    message = None
    if profile and routing.empty_profile(response.get("user") or response["profile"]):
        state, message = "done", "账号资料显示当前帖子数为 0，本轮结束。"
    elif empty and repeat >= 1 and more:
        # End just this scan. An operator can continue beyond the two empty
        # pages. Do not erase the cursor or assert a complete account backup.
        state, message = "done", "连续两页为空页，本轮结束。已保留断点，可继续检查更早的帖子。"
    elif filtered and more and skipped in ("reposts", "excluded"):
        # Advancing cursors with real (but excluded) posts are progress.
        # Do not treat a history of reposts as repeated copies of one page.
        message = (
            "本页只有转帖。" if skipped == "reposts" else "本页没有目标作者的原帖。"
        ) + "继续查看更早的帖子。"
    elif filtered and repeat >= 5 and more:
        state, message = "retry", "连续多页没有符合条件的帖子，稍后继续翻页。"
    elif cycle or (not empty and not filtered and repeat >= 2 and more):
        state, message = "retry", "来源反复返回相同页面，稍后从断点继续。"
    stalled = state == "retry"
    if response.get("retryAfter") and state != "done":
        state, message = "retry", "来源要求暂停，已保存当前进度。"
    if timeline:
        # A blank head gives no evidence of a completed history. Repeated
        # empty continuations are still governed by the normal end rules.
        # A recovery which returned only cursor placeholders or a separate
        # pin did not actually verify the missing list.
        blank = (
            not ids
            and not more
            and (
                (not payload.get("cursor") and not response.get("pinned"))
                or (run["rechecking"] and not has_posts)
            )
        )
        if run["rechecking"] and empty and more and repeat >= 1:
            blank = True
        wait = response.get("retryAfter", 0)
        if blank or (not wait and state == "retry" and run["retries"] >= 1):
            known_empty = empty or response.get("pageState") == "end" or skipped in (
                "reposts", "excluded"
            )
            routing.transition(db, run, accepted=True, blank=blank and known_empty, retry_after=wait)
            return
        if run["listing"] not in routing.REPLIES and state == "done":
            routing.transition(db, run, accepted=True, complete=True, retry_after=wait)
            return
    # A saved page with an explicit wait made progress. Counting that wait
    # as a failure can otherwise abort a healthy, rate-limited scan.
    retries = run["retries"] + 1 if stalled else 0
    if stop := private_retry_stop(failures=retries):
        state, message = "failed", stop
    delay = fx.INTERVAL
    quota = None
    if state not in ("done", "failed"):
        budget = fx._budget(db, run["session_tag"])
        quota = budget["quotaAt"]
        if quota:
            state, message = "quota", fx.QUOTA_MESSAGE
        elif state == "retry":
            if response.get("retryAfter"):
                delay = max(fx.INTERVAL, min(int(response["retryAfter"]), 2147483647))
            else:
                delay = RETRY_DELAYS[min(retries - 1, len(RETRY_DELAYS) - 1)]
    if not db.execute(
        """UPDATE private_fx_runs SET state=%s, target_uid=coalesce(target_uid,%s),alternate_profile=false,
        pages=pages+%s, page_tag=%s,repeats=%s, message=%s,retries=%s,
        round_empty=round_empty AND %s,
        due_at=coalesce(%s::timestamptz,CASE WHEN %s THEN clock_timestamp()+make_interval(secs=>%s) END),
        changed_at=clock_timestamp()
        WHERE run_id=%s AND state='running' AND changed_at=%s RETURNING run_id""",
        (
            state,
            uid,
            int(not profile),
            page_tag,
            repeat,
            message,
            retries,
            profile or empty,
            quota,
            state in ("queued", "retry"),
            delay,
            run["run_id"],
            run["changed_at"],
        ),
    ).fetchone():
        raise fx.Refused("本次授权已停止。")


def _revalidate(db, run):
    if run["code_tag"] != _digest(fx._code().decode()) or run["session_tag"] != fx.session_tag():
        raise fx.Refused("管理码或个人会话已变化，请重新确认。")
    target = fx._eligible(db, str(run["job_id"]))
    if (
        target["kind"] != run["kind"]
        or target["target"] != run["subject"]
        or target["observedAt"] != run["observed_at"].isoformat()
        or (target["uid"] and run["target_uid"] and target["uid"] != run["target_uid"])
    ):
        raise fx.Refused("原任务或账号已改变，请重新确认。")


def _next(db, run):
    guard(db)
    _revalidate(db, run)
    if run["state"] == "running":
        _retry(db, run, "上次请求中断，稍后从断点继续。")
        return None
    try:
        seq, target, tag, payload, due = fx.authorize_page(
            db, {"id": str(run["job_id"])}, auto=True
        )
    except fx.Refused as exc:
        if exc.reason == "quota":
            _quota(db, run, exc.until)
        elif exc.reason in ("rate", "provider", "busy"):
            db.execute(
                """UPDATE private_fx_runs SET state='retry',due_at=greatest(%s,clock_timestamp()+interval '1 minute'),
                message=%s,changed_at=clock_timestamp() WHERE run_id=%s""",
                (
                    exc.until,
                    "等待上一请求结束。" if exc.reason == "busy" else "等待来源解除限流。",
                    run["run_id"],
                ),
            )
        else:
            raise
        return None
    if tag != run["session_tag"]:
        raise fx.Refused("个人会话已变化，请重新确认。")
    if due:
        db.execute(
            """UPDATE private_fx_runs SET state='waiting',due_at=%s,
            changed_at=clock_timestamp(),message='等待请求间隔。' WHERE run_id=%s""",
            (due, run["run_id"]),
        )
        return None
    run["changed_at"] = db.execute(
        """UPDATE private_fx_runs SET state='running',due_at=NULL,
        requests=requests+1,message=NULL,changed_at=clock_timestamp() WHERE run_id=%s RETURNING changed_at""",
        (run["run_id"],),
    ).fetchone()["changed_at"]
    run["state"] = "running"
    return seq, target, tag, payload


def _request(run, prepared):
    seq, target, tag, payload = prepared
    wire = payload
    if payload["kind"] == "profile" and run["alternate_profile"]:
        wire = {**payload, "listing": "profile_result"}
    elif payload["kind"] != "profile" and run["listing"] not in ("replies", "status"):
        wire = {**payload, "listing": run["listing"]}
    try:
        response = fx.launch(wire)
    except Exception:
        response = {"code": 502, "reason": "transport"}

    def progress(db, uid, count, more):
        _advance(db, run, payload, response, uid, more)

    try:
        fx._finish(seq, target, tag, payload, response, on_success=progress)
    except fx.Refused as exc:
        if access_refused(response.get("reason")):
            raise
        if response.get("reason") != "transport" and can_switch(
            private=True,
            status=response.get("code"),
            reason=response.get("reason"),
            retry_after=response.get("retryAfter") or exc.seconds,
        ):
            with fx.connect() as db:
                if payload["kind"] == "profile":
                    _retry(
                        db, run, "账号资料暂不可用，将换用另一种资料查询方式。", switch_profile=True
                    )
                else:
                    routing.transition(db, run)
            return
        code = response.get("code")
        if (
            code in (408, 425, 429)
            or (code == 404 and payload["kind"] == "timeline")
            or (isinstance(code, int) and 500 <= code <= 599)
        ):
            message = (
                "来源已限流，等待恢复。"
                if code == 429 or exc.seconds
                else "来源暂时无法返回这一页，稍后从断点继续。"
            )
            with fx.connect() as db:
                _retry(db, run, message, exc.seconds)
            return
        raise


def tick():
    """Advance at most one page. No long-running transactions during HTTP."""
    run = None
    try:
        with fx._exclusive():
            with fx.connect() as db:
                _lock(db)
                run = db.execute(f"""SELECT *,extract(epoch FROM due_at-clock_timestamp()) AS wait
                         FROM private_fx_runs WHERE {ACTIVE}
                         ORDER BY (state='retry'),due_at NULLS FIRST,run_id LIMIT 1 FOR UPDATE""").fetchone()
                if not run:
                    return 60
                if run["state"] == "running":
                    # A stale reservation may only be retried after the same
                    # two-minute grace period used by the shared budget.
                    if db.execute(
                        """SELECT 1 FROM private_fx_requests WHERE job_id=%s
                       AND result='running' AND finished_at IS NULL
                       AND started_at>clock_timestamp()-interval '2 minutes' LIMIT 1""",
                        (run["job_id"],),
                    ).fetchone():
                        return 5
                # Older workers could leave a six-hour retry pending indefinitely.
                # End it before waiting for the deadline or reserving another call.
                if routing.finish_legacy_partial(db, run) or _stop_if_exhausted(db, run):
                    return 0.1
                if run["wait"] and run["wait"] > 0:
                    if run["wait"] > 5:
                        _revalidate(db, run)
                    return min(60, float(run["wait"]))
                prepared = _next(db, run)
            if prepared:
                _request(run, prepared)
            return 0.1
    except fx.Refused as exc:
        if run:
            _failed(run, str(exc))
        return 2
    except Exception:
        if run:
            with fx.connect() as db:
                _retry(db, run, "本次处理意外中断，稍后从断点继续。")
        return 15


def loop(stopped):
    # The event lets a new confirmation wake an idle worker immediately.
    # Check the drain signal even when waiting for a long rolling window.
    while not stopped.is_set():
        supervisor.pulse()
        WAKE.clear()
        try:
            delay = tick() if (fx.STATE / "access-code.txt").exists() else 60
        except Exception:
            delay = 15
        until = time.monotonic() + delay
        while not stopped.is_set():
            left = until - time.monotonic()
            if left <= 0 or WAKE.wait(min(0.25, left)):
                break

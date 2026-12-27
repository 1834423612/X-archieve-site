"""A browser signs in once. A separate, explicit grant is scoped to one job."""

import hashlib
import secrets
import threading
import time

from flask import Blueprint, jsonify, request

from . import private_fx as fx
from .ingest import guard

admin = Blueprint("fx_admin", __name__, url_prefix="/api/private-fx")
admin.register_error_handler(fx.Refused, fx.refused)
COOKIE = "xarchive_fx_admin"
PATH = "/api/private-fx"
WAKE = threading.Event()
ACTIVE = "state IN ('queued','running','waiting')"


def _digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def _session(db):
    token = request.cookies.get(COOKIE, "")
    if len(token) != 43 or not (fx.STATE / "access-code.txt").is_file():
        return None
    return db.execute(
        """SELECT token_hash,code_tag,expires_at FROM private_fx_admin
        WHERE token_hash=%s AND origin=%s AND code_tag=%s AND expires_at>clock_timestamp()""",
        (_digest(token), request.host_url.rstrip("/"), _digest(fx._code().decode())),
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
            (_digest(token), tag, request.host_url.rstrip("/")),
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
        token = _digest(request.cookies.get(COOKIE, ""))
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
        if db.execute(f"SELECT 1 FROM private_fx_runs WHERE {ACTIVE}").fetchone():
            raise fx.Refused("已有账号正在处理。")
        guard(db)
        _, target, tag, payload, due = fx.authorize_page(db, data, preview=True)
        jid = int(target["id"])
        listing = "replies"
        if payload.get("cursor"):
            listing = db.execute(
                "SELECT listing FROM private_fx_progress WHERE job_id=%s", (jid,)
            ).fetchone()["listing"]
        db.execute("DELETE FROM private_fx_runs WHERE job_id=%s", (jid,))
        db.execute(
            """INSERT INTO private_fx_runs
            (job_id,owner_hash,code_tag,session_tag,kind,subject,target_uid,observed_at,listing,state,due_at)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s)""",
            (
                jid,
                user["token_hash"],
                user["code_tag"],
                tag,
                target["kind"],
                target["target"],
                target["uid"],
                target["observedAt"],
                listing,
                due,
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
                  changed_at=clock_timestamp() WHERE run_id=%s AND {ACTIVE}""",
            (message, run["run_id"]),
        )


def _advance(db, run, payload, response, uid, more):
    # This update and the shared archive commit atomically. A stop or logout
    # during the request invalidates the grant and rolls back the page.
    profile = payload["kind"] == "profile"
    timeline = payload["kind"] == "timeline"
    repeat = 0
    page_tag = None
    if timeline:
        ids = [r.get("id") for r in response["results"] if isinstance(r, dict)]
        page_tag = _digest(str(sorted(str(i) for i in ids)))
        if run["page_tag"] == page_tag:
            repeat = run["repeats"] + 1
        db.execute(
            "UPDATE private_fx_progress SET listing=%s WHERE job_id=%s",
            (run["listing"], run["job_id"]),
        )
    state = "queued" if profile or (timeline and more) else "done"
    message = None
    if response.get("retryAfter"):
        state, message = "failed", "来源要求暂停，已保存当前进度。"
    elif repeat >= 2 and more:
        state, message = "failed", "来源连续三页重复，请稍后从断点继续。"
    elif run["listing"] == "statuses":
        message = "已使用帖子列表，部分回复可能缺失。"
    if not db.execute(
        """UPDATE private_fx_runs SET state=%s, target_uid=coalesce(target_uid,%s),
        pages=pages+%s, page_tag=%s,repeats=%s, message=%s,
        due_at=CASE WHEN %s THEN clock_timestamp()+make_interval(secs=>%s) END,
        changed_at=clock_timestamp()
        WHERE run_id=%s AND state='running' RETURNING run_id""",
        (
            state,
            uid,
            int(not profile),
            page_tag,
            repeat,
            message,
            state == "queued",
            fx.INTERVAL,
            run["run_id"],
        ),
    ).fetchone():
        raise fx.Refused("本次授权已停止。")


def _revalidate(db, run):
    if run["state"] == "running":
        raise fx.Refused("此前请求意外中断，请确认后从断点继续。")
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
    seq, target, tag, payload, due = fx.authorize_page(db, {"id": str(run["job_id"])}, auto=True)
    if tag != run["session_tag"]:
        raise fx.Refused("个人会话已变化，请重新确认。")
    if due:
        db.execute(
            """UPDATE private_fx_runs SET state='waiting',due_at=%s,
            changed_at=clock_timestamp(),message='等待请求间隔或额度恢复。' WHERE run_id=%s""",
            (due, run["run_id"]),
        )
        return None
    db.execute(
        """UPDATE private_fx_runs SET state='running',due_at=NULL,
        requests=requests+1,changed_at=clock_timestamp() WHERE run_id=%s""",
        (run["run_id"],),
    )
    return seq, target, tag, payload


def _request(run, prepared):
    seq, target, tag, payload = prepared
    wire = payload
    if payload["kind"] == "timeline" and run["listing"] == "statuses":
        wire = {**payload, "listing": "statuses"}
    try:
        response = fx.launch(wire)
    except Exception:
        response = {"code": 502}

    def progress(db, uid, count, more):
        _advance(db, run, payload, response, uid, more)

    try:
        fx._finish(seq, target, tag, payload, response, on_success=progress)
    except fx.Refused:
        if (
            payload["kind"] == "timeline"
            and not payload.get("cursor")
            and run["listing"] == "replies"
            and response.get("code") == 404
            and response.get("reason") == "route_not_found"
            and not response.get("retryAfter")
        ):
            # Each page, including the alternate route, must obtain a fresh
            # reservation. Never move a cursor between query types.
            with fx.connect() as db:
                db.execute(
                    """UPDATE private_fx_runs SET state='waiting',listing='statuses',
                    message='回复接口不可用，等待改用帖子列表。',changed_at=clock_timestamp(),
                    due_at=clock_timestamp()+make_interval(secs=>%s)
                    WHERE run_id=%s AND state='running'""",
                    (fx.INTERVAL, run["run_id"]),
                )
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
                         FROM private_fx_runs WHERE {ACTIVE} FOR UPDATE""").fetchone()
                if not run:
                    return 60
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
            _failed(run, "本次处理意外中断，已停止自动查询。")
        return 15


def loop(stopped):
    # The event lets a new confirmation wake an idle worker immediately.
    # Check the drain signal even when waiting for a long rolling window.
    while not stopped.is_set():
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

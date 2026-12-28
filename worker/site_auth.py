"""Local archive accounts. These sessions never authenticate upstream requests."""

import hashlib
import hmac
import os
import re
import secrets
import stat
from contextlib import suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore

from flask import Blueprint, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from .database import ROOT, connect

auth = Blueprint("site_auth", __name__, url_prefix="/api/auth")
_COOKIE = "xarchive_session"
_LIFETIME = 30 * 24 * 60 * 60
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")
_USERNAME = re.compile(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{2,31}")
_PASSWORD_METHOD = "scrypt:32768:8:3"
_HASH_SLOTS = BoundedSemaphore(2)
_PERMISSIONS = {
    "canCaptureAccount": "can_capture_account",
    "canCapturePost": "can_capture_post",
    "canDeletePost": "can_delete_post",
    "canDeleteMedia": "can_delete_media",
    "canViewProtected": "can_view_protected",
}
_PROFILE = "id,username,role," + ",".join(_PERMISSIONS.values())


def _digest(value):
    return hashlib.sha256(value.encode()).digest()


def _setup_file():
    return ROOT / ".state" / "admin-setup.txt"


def _has_admin(db):
    return (
        db.execute("SELECT 1 FROM site_users WHERE role='admin' LIMIT 1").fetchone()
        is not None
    )


def _setup_hash(db):
    # All startup processes and first-admin requests share the same transaction lock.
    db.execute("SELECT pg_advisory_xact_lock(735399403)")
    if _has_admin(db):
        return None
    row = db.execute("SELECT code_hash FROM site_admin_setup").fetchone()
    return row["code_hash"] if row else b""


def _discard_code():
    # The database consumes the code atomically even on a read-only filesystem.
    with suppress(OSError):
        _setup_file().unlink(missing_ok=True)


def prepare():
    """Create a private one-time setup code once the migrations have run."""
    path = _setup_file()
    with connect() as db:
        expected = _setup_hash(db)
        if expected is None:
            db.execute("DELETE FROM site_admin_setup")
            _discard_code()
            return
        path.parent.mkdir(mode=0o700, exist_ok=True)
        if expected:
            with suppress(FileNotFoundError, UnicodeError):
                info = path.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_uid == os.getuid()
                    and stat.S_IMODE(info.st_mode) == 0o600
                    and info.st_size <= 45
                ):
                    code = path.read_text(encoding="ascii").strip()
                    if _TOKEN.fullmatch(code) and hmac.compare_digest(
                        _digest(code), expected
                    ):
                        return

        code = secrets.token_urlsafe(32)
        with NamedTemporaryFile("w", dir=path.parent, delete=False) as temp:
            temp.write(code + "\n")
        try:
            Path(temp.name).replace(path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
        db.execute(
            """INSERT INTO site_admin_setup(code_hash) VALUES (%s)
               ON CONFLICT (singleton) DO UPDATE SET code_hash=excluded.code_hash""",
            (_digest(code),),
        )


def _user(row):
    return {
        "id": row["id"],
        "username": row["username"],
        "role": row["role"],
        **{
            field: row["role"] == "admin" or row[column]
            for field, column in _PERMISSIONS.items()
        },
    }


def _cookie_digest():
    token = request.cookies.get(_COOKIE, "")
    return _digest(token) if _TOKEN.fullmatch(token) else None


def _request_marker():
    # An outer Flask app context can outlive a request. Do not share g's
    # identity across clients, or retain a request containing credentials.
    return request.environ.setdefault("xarchive.site_request", object())


def _remember(user):
    g._site_request = _request_marker()
    g._site_user = user


def current_user():
    """Cache only for this request, so revocations affect existing sessions."""
    if g.get("_site_request") is not _request_marker():
        row = None
        if token := _cookie_digest():
            with connect() as db:
                row = db.execute(
                    f"""SELECT {_PROFILE} FROM site_users u JOIN site_sessions s ON u.id=s.user_id
                       WHERE s.token_hash=%s AND s.expires_at>now()""",
                    (token,),
                ).fetchone()
        _remember(_user(row) if row else None)
    return g._site_user


def _cookie_options():
    forwarded = (
        request.headers.get("X-Forwarded-Proto", "").split(",")[0].strip().lower()
    )
    return {
        "httponly": True,
        "secure": request.is_secure or forwarded == "https",
        "samesite": "Lax",
        "path": "/",
    }


def _sign_in(db, row):
    token = secrets.token_urlsafe(32)
    db.execute(
        "DELETE FROM site_sessions WHERE expires_at<=now() OR token_hash=%s",
        (_cookie_digest(),),
    )
    db.execute(
        """INSERT INTO site_sessions(token_hash,user_id,expires_at)
           VALUES (%s,%s,now()+%s*interval '1 second')""",
        (_digest(token), row["id"], _LIFETIME),
    )
    _remember(_user(row))
    response = jsonify(user=g._site_user)
    response.set_cookie(_COOKIE, token, max_age=_LIFETIME, **_cookie_options())
    return response


def _too_many(seconds):
    return {"error": "操作太频繁，请稍后再试。"}, 429, {"Retry-After": str(seconds)}


def _limit_attempts(register, username):
    # Reserve attempts before running scrypt. Counters survive worker restarts
    # and an over-limit request never extends the five-minute window.
    ip = request.remote_addr or "local"
    limits = (
        [(f"register:{ip}", 10)]
        if register
        else [(f"login:{ip}", 40), (f"user:{username.lower()}", 10)]
    )
    with connect() as db:
        db.execute("DELETE FROM site_auth_attempts WHERE expires_at<=now()")
        for key, limit in limits:
            blocked = db.execute(
                """INSERT INTO site_auth_attempts(bucket,hits,expires_at)
                   VALUES (%s,1,now()+interval '5 minutes')
                   ON CONFLICT (bucket) DO UPDATE
                     SET hits=least(site_auth_attempts.hits+1,%s)
                   RETURNING hits, greatest(1, ceil(extract(epoch FROM expires_at-now()))) AS seconds""",
                (_digest(key), limit + 1),
            ).fetchone()
            if blocked["hits"] > limit:
                return _too_many(int(blocked["seconds"]))


@auth.before_request
def _validate_request():
    if request.method in ("POST", "PATCH"):
        request.max_content_length = 8192
        if not request.is_json:
            return {"error": "请提交 JSON 数据。"}, 415
        if not isinstance(request.get_json(silent=True), dict):
            return {"error": "请求格式无效。"}, 400


@auth.get("/session")
def session():
    user = current_user()
    with connect() as db:
        return {"user": user, "setupRequired": not _has_admin(db)}


@auth.post("/register")
def register():
    return _credentials(register=True)


@auth.post("/login")
def login():
    return _credentials(register=False)


@auth.post("/logout")
def logout():
    if token := _cookie_digest():
        with connect() as db:
            db.execute("DELETE FROM site_sessions WHERE token_hash=%s", (token,))
    _remember(None)
    response = jsonify(user=None)
    response.delete_cookie(_COOKIE, **_cookie_options())
    return response


def valid_password(password):
    return (
        isinstance(password, str)
        and 12 <= len(password) <= 128
        and bool(password.strip())
        and not re.search(r"[\ud800-\udfff]", password)
    )


def _credentials(*, register):
    data = request.get_json()
    fields = (
        {"username", "password", "setupCode"} if register else {"username", "password"}
    )
    username, password, code = (
        data.get("username"),
        data.get("password"),
        data.get("setupCode", ""),
    )
    if data.keys() - fields or not isinstance(code, str):
        return {"error": "注册或登录参数无效。"}, 400
    if not isinstance(username, str) or not _USERNAME.fullmatch(username):
        return {
            "error": "用户名需为 3–32 个字母、数字、下划线、点或短横线，不能以点或短横线开头。"
        }, 400
    if not valid_password(password):
        return {"error": "密码需为 12–128 个字符，不能全为空白。"}, 400
    if limited := _limit_attempts(register, username):
        return limited
    if not _HASH_SLOTS.acquire(blocking=False):
        return _too_many(2)
    try:
        if register:
            return _register(username, password, code.strip())
        with connect() as db:
            row = db.execute(
                'SELECT * FROM site_users WHERE lower(username COLLATE "C")=%s',
                (username.lower(),),
            ).fetchone()
        # Missing usernames take the same password verification path.
        stored = (
            row["password_hash"] if row else f"{_PASSWORD_METHOD}$unused$" + "0" * 128
        )
        if not check_password_hash(stored, password) or not row:
            return {"error": "用户名或密码错误。"}, 401
        with connect() as db:
            # Serialize session creation with password changes and revocation
            # without holding a row lock during the expensive password check.
            row = db.execute(
                f"""SELECT {_PROFILE} FROM site_users
                    WHERE id=%s AND password_hash=%s FOR SHARE""",
                (row["id"], stored),
            ).fetchone()
            if not row:
                return {"error": "用户名或密码错误。"}, 401
            db.execute(
                "DELETE FROM site_auth_attempts WHERE bucket=%s",
                (_digest(f"user:{username.lower()}"),),
            )
            return _sign_in(db, row)
    finally:
        _HASH_SLOTS.release()


def _register(username, password, code):
    hashed = generate_password_hash(password, method=_PASSWORD_METHOD)
    with connect() as db:
        if code:
            expected = _setup_hash(db)
            if (
                not expected
                or not _TOKEN.fullmatch(code)
                or not hmac.compare_digest(expected, _digest(code))
            ):
                return {"error": "管理员设置码无效或已使用。"}, 403
        row = db.execute(
            """INSERT INTO site_users(username,password_hash,role,can_capture_account,
                                      can_capture_post,can_delete_post,can_delete_media,can_view_protected)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *""",
            (
                username,
                hashed,
                "admin" if code else "user",
                *(bool(code) for _ in _PERMISSIONS),
            ),
        ).fetchone()
        if not row:
            return {"error": "用户名已被使用。"}, 409
        if code:
            db.execute("DELETE FROM site_admin_setup")
        response = _sign_in(db, row)
    if code:
        _discard_code()
    return response, 201


@auth.get("/users")
@auth.get("/users/<int:user_id>")
@auth.patch("/users/<int:user_id>")
def users(user_id=None):
    viewer = current_user()
    if not viewer:
        return {"error": "请先登录。"}, 401
    if viewer["role"] != "admin":
        return {"error": "仅管理员可管理站点用户。"}, 403
    with connect() as db:
        if user_id is None:
            return {
                "users": [
                    _user(row)
                    for row in db.execute(
                        f"SELECT {_PROFILE} FROM site_users ORDER BY id"
                    )
                ],
                "pendingCounts": {
                    str(row["owner_id"]): row["total"]
                    for row in db.execute(
                        """SELECT owner_id, count(*) AS total FROM site_bindings
                           WHERE state='pending' GROUP BY owner_id"""
                    )
                },
            }
        if not 0 < user_id < 2**63:
            return {"error": "没有找到这个用户。"}, 404
        if request.method in ("GET", "HEAD"):
            row = db.execute(
                f"SELECT {_PROFILE},created_at FROM site_users WHERE id=%s", (user_id,)
            ).fetchone()
            if not row:
                return {"error": "没有找到这个用户。"}, 404
            # The global inbox is bounded. Select this owner's records directly,
            # without opening the member's session or reading their archive.
            bindings = db.execute(
                """SELECT id,handle,state,requested_at AS "requestedAt",
                          decided_at AS "decidedAt"
                   FROM site_bindings WHERE owner_id=%s
                   ORDER BY (state='pending') DESC,requested_at DESC,id DESC""",
                (user_id,),
            ).fetchall()
            return {
                "user": _user(row),
                "createdAt": row["created_at"],
                "bindings": bindings,
            }
        fields = request.get_json()
        if not fields or any(
            k not in _PERMISSIONS or type(v) is not bool for k, v in fields.items()
        ):
            return {"error": "请选择要更新的权限，并使用布尔值。"}, 400
        row = db.execute(
            """UPDATE site_users SET can_capture_account=coalesce(%s,can_capture_account),
                       can_capture_post=coalesce(%s,can_capture_post),
                       can_delete_post=coalesce(%s,can_delete_post),
                       can_delete_media=coalesce(%s,can_delete_media),
                       can_view_protected=coalesce(%s,can_view_protected)
               WHERE id=%s AND role='user' RETURNING *""",
            (*(fields.get(k) for k in _PERMISSIONS), user_id),
        ).fetchone()
        if not row:
            if db.execute(
                "SELECT 1 FROM site_users WHERE id=%s", (user_id,)
            ).fetchone():
                return {"error": "不能修改管理员权限。"}, 403
            return {"error": "没有找到这个用户。"}, 404
        return {"user": _user(row)}

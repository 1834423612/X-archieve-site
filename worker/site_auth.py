"""Local archive accounts. These sessions never authenticate upstream requests."""

import hashlib
import hmac
import os
import re
import secrets
import stat
from contextlib import nullcontext, suppress
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import BoundedSemaphore

from flask import Blueprint, g, jsonify, request
from werkzeug.security import check_password_hash, generate_password_hash

from . import author_annotations, site_profile
from .database import ROOT, connect

auth = Blueprint("site_auth", __name__, url_prefix="/api/auth")
_COOKIE = "xarchive_session"
_LIFETIME = 30 * 24 * 60 * 60
_MAX_ACCOUNTS = 5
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
    "canExport": "can_export",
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
            stack = request.environ.get("xarchive.reader_stack")
            if stack is not None:
                request.environ["xarchive.reader_db"] = stack.enter_context(connect())
            with (nullcontext(request.environ["xarchive.reader_db"]) if stack is not None else connect()) as db:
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


def _changed():
    return {"error": "当前账号已变更，请刷新页面。", "code": "account_changed"}, 409


def check_viewer():
    """An expected viewer can only reject a request, never authenticate one."""
    expected = request.headers.get("X-Archive-User")
    viewers = request.args.getlist("viewer")
    guest = request.endpoint in ("site_auth.login", "site_auth.register")
    if not guest and expected is None and not viewers:
        return None
    user = current_user()
    if guest and user:
        return _changed()
    actual = str(user["id"]) if user else "0"
    if (expected is not None and expected != actual) or (
        viewers and viewers != [actual]
    ):
        if not user:
            return {"error": "请先登录。"}, 401
        return _changed()


def _browser_sessions(db, *, lock=False):
    # Lock at most five live sessions, current first. A concurrent switch
    # rotates the token, so a delayed second mutation cannot target its successor.
    return db.execute(
        f"""SELECT {_PROFILE},s.browser_id,s.token_hash
           FROM site_sessions active JOIN site_sessions s USING(browser_id)
           JOIN site_users u ON u.id=s.user_id
           WHERE active.token_hash=%s AND active.expires_at>clock_timestamp()
             AND s.expires_at>clock_timestamp()
           ORDER BY (active.user_id=s.user_id) DESC,s.selected_at DESC,s.user_id"""
        + (" FOR UPDATE OF active,s" if lock else ""),
        (_cookie_digest(),),
    ).fetchall()


def _account_list(db, rows):
    return {
        "currentId": rows[0]["id"],
        "accounts": [
            site_profile.display(
                db, {k: row[k] for k in ("id", "username", "role")}, parked=index != 0
            )
            for index, row in enumerate(rows)
        ],
    }


def _selected(row, token):
    _remember(_user(row))
    response = jsonify(user=g._site_user)
    response.set_cookie(_COOKIE, token, max_age=_LIFETIME, **_cookie_options())
    return response


def _park(db, row):
    # The inactive session retains its original expiry and revocation semantics.
    # A random placeholder replaces the previous digest; it cannot be replayed.
    db.execute(
        "UPDATE site_sessions SET token_hash=%s WHERE token_hash=%s",
        (secrets.token_bytes(32), row["token_hash"]),
    )


def _sign_in(db, row, *, add=False):
    token = secrets.token_urlsafe(32)
    group = None
    if add:
        sessions = _browser_sessions(db, lock=True)
        if not sessions:
            return _changed()
        if any(s["id"] == row["id"] for s in sessions):
            return {"error": "这个账号已登录，请直接切换。"}, 409
        if len(sessions) >= _MAX_ACCOUNTS:
            return {"error": "最多同时登录 5 个账号，请先移除一个。"}, 409
        group = sessions[0]["browser_id"]
        _park(db, sessions[0])
    db.execute(
        "DELETE FROM site_sessions WHERE expires_at<=clock_timestamp() OR token_hash=%s",
        (_cookie_digest(),),
    )
    db.execute(
        """INSERT INTO site_sessions(token_hash,user_id,expires_at,browser_id)
           VALUES (%s,%s,now()+%s*interval '1 second',coalesce(%s::uuid,gen_random_uuid()))""",
        (_digest(token), row["id"], _LIFETIME, group),
    )
    return _selected(row, token)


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
        result = {
            "user": site_profile.display(db, user),
            "setupRequired": not _has_admin(db),
        }
        if notes := author_annotations.aliases(db, user):
            result["authorAliases"] = notes
        return result


@auth.route("/profile", methods=["GET", "PATCH"])
def profile():
    user = current_user()
    if not user:
        return {"error": "请先登录。"}, 401
    if request.args:
        return {"error": "请使用当前账号的资料设置。"}, 400
    with connect() as db:
        if request.method == "PATCH":
            if request.headers.get("X-Archive-User") != str(user["id"]):
                return {"error": "请从当前账号页面操作。"}, 400
            return site_profile.save(
                db, user["id"], _cookie_digest(), request.get_json()
            )
        return site_profile.settings(db, user["id"])


@auth.post("/register")
def register():
    return _credentials(register=True)


@auth.post("/login")
def login():
    return _credentials(register=False)


@auth.get("/accounts")
@auth.post("/add")
@auth.post("/switch")
@auth.post("/remove")
def device_accounts():
    user = current_user()
    if not user:
        return {"error": "请先登录。"}, 401
    expected = request.headers.get("X-Archive-User")
    if not expected or request.args:
        return {"error": "请从当前账号页面操作。"}, 400
    if expected != str(user["id"]):
        return _changed()
    if request.method in ("GET", "HEAD"):
        with connect() as db:
            rows = _browser_sessions(db)
            return _account_list(db, rows) if rows else _changed()
    if request.path.endswith("/add"):
        return _credentials(register=False, add=True)
    data = request.get_json()
    uid = data.get("id")
    if set(data) != {"id"} or type(uid) is not int or not 0 < uid < 2**63:
        return {"error": "请选择已登录的账号。"}, 400
    with connect() as db:
        rows = _browser_sessions(db, lock=True)
        if not rows:
            return _changed()
        if uid == rows[0]["id"]:
            return {"error": "这是当前账号。"}, 400
        target = next((r for r in rows if r["id"] == uid), None)
        if not target:
            return {"error": "找不到该账号，请重新登录。"}, 404
        if request.path.endswith("/remove"):
            db.execute(
                "DELETE FROM site_sessions WHERE token_hash=%s", (target["token_hash"],)
            )
            return _account_list(db, [r for r in rows if r["id"] != uid])
        _park(db, rows[0])
        return _activate(db, target)


def _activate(db, row):
    token = secrets.token_urlsafe(32)
    db.execute(
        """UPDATE site_sessions SET token_hash=%s,selected_at=clock_timestamp()
                  WHERE token_hash=%s""",
        (_digest(token), row["token_hash"]),
    )
    return _selected(row, token)


@auth.post("/logout")
def logout():
    if request.args:
        return {"error": "退出参数无效。"}, 400
    if _cookie_digest():
        with connect() as db:
            rows = _browser_sessions(db, lock=True)
            if not rows:
                return _changed()
            db.execute(
                "DELETE FROM site_sessions WHERE token_hash=%s",
                (rows[0]["token_hash"],),
            )
            if len(rows) > 1:
                return _activate(db, rows[1])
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


def _credentials(*, register, add=False):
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
            return _sign_in(db, row, add=add)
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
        # The role supplies admin access. Separate grants must remain opt-in
        # if this account is ever returned to an ordinary user.
        row = db.execute(
            """INSERT INTO site_users(username,password_hash,role)
               VALUES (%s,%s,%s) ON CONFLICT DO NOTHING RETURNING *""",
            (username, hashed, "admin" if code else "user"),
        ).fetchone()
        if not row:
            return {"error": "用户名已被使用。"}, 409
        if code:
            db.execute("DELETE FROM site_admin_setup")
        response = _sign_in(db, row)
    if code:
        _discard_code()
    return response, 201


def lock_admin(db, viewer):
    """Serialize permission edits with setup and role changes, then recheck authority."""
    db.execute("SELECT pg_advisory_xact_lock(735399403)")
    active = db.execute(
        """SELECT u.role FROM site_users u JOIN site_sessions s ON s.user_id=u.id
           WHERE u.id=%s AND s.token_hash=%s AND s.expires_at>clock_timestamp()
           FOR SHARE OF u,s""",
        (viewer["id"], _cookie_digest()),
    ).fetchone()
    if not active:
        return {"error": "登录已失效，请重新登录。"}, 401
    if active["role"] != "admin":
        return {"error": "当前账号已无管理员权限。"}, 403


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
            rows = db.execute(f"SELECT {_PROFILE} FROM site_users ORDER BY id")
            return {
                "users": site_profile.directory(db, [_user(row) for row in rows]),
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
                "user": site_profile.directory(db, [_user(row)])[0],
                "createdAt": row["created_at"],
                "bindings": bindings,
            }
        fields = request.get_json()
        if not fields or any(
            k not in _PERMISSIONS or type(v) is not bool for k, v in fields.items()
        ):
            return {"error": "请选择要更新的权限，并使用布尔值。"}, 400
        if denied := lock_admin(db, viewer):
            return denied
        row = db.execute(
            """UPDATE site_users SET can_capture_account=coalesce(%s,can_capture_account),
                       can_capture_post=coalesce(%s,can_capture_post),
                       can_delete_post=coalesce(%s,can_delete_post),
                       can_delete_media=coalesce(%s,can_delete_media),
                       can_view_protected=coalesce(%s,can_view_protected),
                       can_export=coalesce(%s,can_export)
               WHERE id=%s AND role='user' RETURNING *""",
            (*(fields.get(k) for k in _PERMISSIONS), user_id),
        ).fetchone()
        if not row:
            if db.execute(
                "SELECT 1 FROM site_users WHERE id=%s", (user_id,)
            ).fetchone():
                return {"error": "不能修改管理员权限。"}, 403
            return {"error": "没有找到这个用户。"}, 404
        return {"user": site_profile.directory(db, [_user(row)])[0]}

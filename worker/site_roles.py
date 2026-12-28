"""Change a local account's role without altering its individual grants."""

from flask import request

from . import site_auth


def change_role(user_id):
    actor = site_auth.current_user()
    if not actor:
        return {"error": "请先登录。"}, 401
    if actor["role"] != "admin":
        return {"error": "仅管理员可调整用户类型。"}, 403

    data = request.get_json()
    if (
        request.args
        or set(data) != {"adminId", "username", "role"}
        or type(data["adminId"]) is not int
        or not isinstance(data["username"], str)
        or not site_auth._USERNAME.fullmatch(data["username"])
        or data["role"] not in ("admin", "user")
    ):
        return {"error": "请确认要调整的用户和用户类型。"}, 400
    if not 0 < user_id < 2**63:
        return {"error": "没有找到这个用户。"}, 404
    if actor["id"] != data["adminId"]:
        return {"error": "当前登录账号已切换，请刷新页面后重试。"}, 409
    if actor["id"] == user_id:
        return {"error": "不能修改自己的用户类型，请由另一位管理员调整。"}, 409

    with site_auth.connect() as db:
        # Serialize changes with other admins and initial setup. A different
        # administrator must still be signed in and locked until commit, so
        # simultaneous cross-demotions cannot remove the last administrator.
        db.execute("SELECT pg_advisory_xact_lock(735399403)")
        active = db.execute(
            """SELECT u.role FROM site_users u JOIN site_sessions s ON s.user_id=u.id
               WHERE u.id=%s AND s.token_hash=%s AND s.expires_at>clock_timestamp()
               FOR SHARE OF u,s""",
            (actor["id"], site_auth._cookie_digest()),
        ).fetchone()
        if not active:
            return {"error": "登录已失效，请重新登录。"}, 401
        if active["role"] != "admin":
            return {"error": "当前账号已无管理员权限。"}, 403

        target = db.execute(
            "SELECT username,role FROM site_users WHERE id=%s FOR UPDATE", (user_id,)
        ).fetchone()
        if not target:
            return {"error": "没有找到这个用户。"}, 404
        if target["username"] != data["username"] or target["role"] == data["role"]:
            return {"error": "用户信息已变化，请重新核对。"}, 409

        row = db.execute(
            f"UPDATE site_users SET role=%s WHERE id=%s RETURNING {site_auth._PROFILE}",
            (data["role"], user_id),
        ).fetchone()
        # Never let an existing cookie acquire admin access or keep it after
        # demotion. The next login picks up the new role and original grants.
        db.execute("DELETE FROM site_sessions WHERE user_id=%s", (user_id,))
    return {"user": site_auth._user(row)}

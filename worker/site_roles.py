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
        # Another administrator must remain signed in and locked until commit.
        # Simultaneous cross-demotions cannot remove the last administrator.
        if denied := site_auth.lock_admin(db, actor):
            return denied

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

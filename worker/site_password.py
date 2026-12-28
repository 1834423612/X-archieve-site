"""Password changes affect only the signed-in archive account."""

from flask import jsonify, request

from . import site_auth


def change_password():
    user = site_auth.current_user()
    if not user:
        return {"error": "请先登录。"}, 401
    data = request.get_json()
    if request.args or set(data) != {"currentPassword", "newPassword"}:
        return {"error": "请填写当前密码和新密码。"}, 400
    current, new = data["currentPassword"], data["newPassword"]
    if not site_auth.valid_password(new):
        return {"error": "新密码需为 12–128 个字符，不能全为空白。"}, 400
    incorrect = {"error": "当前密码错误。"}, 400
    if not site_auth.valid_password(current):
        return incorrect
    if limited := site_auth._limit_attempts(False, user["username"]):
        return limited
    if not site_auth._HASH_SLOTS.acquire(blocking=False):
        return site_auth._too_many(2)
    try:
        with site_auth.connect() as db:
            row = db.execute(
                "SELECT password_hash FROM site_users WHERE id=%s", (user["id"],)
            ).fetchone()
        if not row or not site_auth.check_password_hash(row["password_hash"], current):
            return incorrect
        hashed = site_auth.generate_password_hash(new, method=site_auth._PASSWORD_METHOD)
    finally:
        site_auth._HASH_SLOTS.release()

    # Recheck the credential and session after hashing without holding a DB
    # connection during scrypt. Session creation takes a share lock on this row.
    with site_auth.connect() as db:
        updated = db.execute(
            """UPDATE site_users u SET password_hash=%s
               WHERE u.id=%s AND u.password_hash=%s AND EXISTS (
                   SELECT FROM site_sessions s WHERE s.user_id=u.id
                     AND s.token_hash=%s AND s.expires_at>clock_timestamp()
               ) RETURNING u.id""",
            (hashed, user["id"], row["password_hash"], site_auth._cookie_digest()),
        ).fetchone()
        if not updated:
            return {"error": "登录已失效，请重新登录。"}, 401
        db.execute("DELETE FROM site_sessions WHERE user_id=%s", (user["id"],))
        db.execute(
            "DELETE FROM site_auth_attempts WHERE bucket=%s",
            (site_auth._digest("user:" + user["username"].lower()),),
        )
    site_auth._remember(None)
    response = jsonify(changed=True)
    response.delete_cookie(site_auth._COOKIE, **site_auth._cookie_options())
    return response

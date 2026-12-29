"""Resolve an account's own display profile from existing local metadata."""

import re

# Imported IDs and handles are user-supplied. Only an approved binding with a
# stable, visible account link can contribute a shared image or archive name.
_PROFILES = """
WITH approved AS (
    SELECT DISTINCT ON (l.owner_id,l.x_uid) l.owner_id,l.x_uid AS uid,
           coalesce(a.handle,b.handle) AS handle, coalesce(a.name,a.handle,b.handle) AS name,
           coalesce(b.decided_at,b.requested_at) AS linked
    FROM site_bindings b JOIN site_links l
      ON l.owner_id=b.owner_id AND l.kind='handle' AND l.target=b.handle
    JOIN current_authors a ON a.id=l.x_uid
    WHERE b.owner_id=ANY(%(owners)s) AND b.state='approved'
      AND NOT site_reader.restricted(b.owner_id,l.x_uid,NULL)
    ORDER BY l.owner_id,l.x_uid, linked DESC, b.id DESC
), profiles AS (
    SELECT owner_id,uid, coalesce(a.handle,i.handle) AS handle,
           coalesce(a.name,i.name) AS name,
           CASE WHEN a.uid IS NULL THEN 'import' ELSE 'binding' END AS source,
           greatest(a.linked,i.linked_at) AS linked
    FROM approved a FULL JOIN
        (SELECT * FROM site_import_accounts WHERE owner_id=ANY(%(owners)s)) i USING(owner_id,uid)
), ranked AS (
    SELECT p.*,u.profile_x_unlinked,u.profile_x_uid,u.show_x_avatar,
           row_number() OVER (PARTITION BY p.owner_id ORDER BY
               (p.uid=u.profile_x_uid) DESC NULLS LAST,p.linked DESC,p.uid) AS position
    FROM profiles p JOIN site_users u ON u.id=p.owner_id
)
SELECT p.owner_id,p.uid,p.handle,p.name,p.source,
    CASE WHEN p.source='binding' AND %(avatars)s AND p.show_x_avatar THEN (
        SELECT '/api/media/'||v.variant_id
        FROM profile_assets a JOIN media_variants v USING(slot_id)
        WHERE a.user_id=p.uid AND a.role='avatar' AND v.state='verified'
          AND EXISTS (SELECT FROM object_replicas r WHERE r.object_sha256=v.object_sha256
                      AND r.state='verified' AND NOT r.retired)
          AND NOT EXISTS (SELECT FROM site_hidden_media h WHERE h.owner_id=p.owner_id
                          AND h.variant_id=v.variant_id)
        ORDER BY a.last_response_id DESC, v.variant_id DESC LIMIT 1
    ) END AS avatar
FROM ranked p
WHERE (NOT %(active_only)s OR (NOT p.profile_x_unlinked AND p.position=1
       AND (p.profile_x_uid IS NULL OR p.uid=p.profile_x_uid)))
  AND (NOT %(directory)s OR p.source='binding')
ORDER BY p.owner_id,p.position
"""


def _profiles(db, owners, *, avatars=True, active_only=False, directory=False):
    return db.execute(
        _PROFILES,
        {
            "owners": owners,
            "avatars": avatars,
            "active_only": active_only,
            "directory": directory,
        },
    ).fetchall()


def directory(db, users):
    # Rank before filtering out private imports. Otherwise a private selection
    # could silently expose a different, inactive binding in the admin list.
    rows = _profiles(db, [u["id"] for u in users], active_only=True, directory=True)
    by_owner = {profile.pop("owner_id"): profile for profile in rows}
    return [
        {**user, "xProfile": by_owner[user["id"]]} if user["id"] in by_owner else user
        for user in users
    ]


def display(db, user, *, parked=False):
    if not user:
        return user
    profiles = _profiles(db, [user["id"]], avatars=not parked, active_only=True)
    if not profiles:
        return user
    profile = profiles[0]
    profile.pop("owner_id")
    return {**user, "xProfile": {"name": profile["name"]} if parked else profile}


def settings(db, owner):
    prefs = db.execute(
        """SELECT profile_x_uid,profile_x_unlinked,show_x_avatar FROM site_users WHERE id=%s""",
        (owner,),
    ).fetchone()
    profiles = _profiles(db, [owner])
    for profile in profiles:
        profile.pop("owner_id")
    active = profiles[0] if profiles and not prefs["profile_x_unlinked"] else None
    if active and prefs["profile_x_uid"] and active["uid"] != prefs["profile_x_uid"]:
        active = None
    return {
        "profiles": profiles,
        "selectedUid": prefs["profile_x_uid"] if active else None,
        "showAvatar": prefs["show_x_avatar"],
        "xProfile": active,
    }


def save(db, owner, session, fields):
    if (
        not isinstance(fields, dict)
        or not fields
        or fields.keys() - {"selectedUid", "showAvatar", "unlink"}
    ):
        return {"error": "请选择显示账号或头像设置。"}, 400
    if "unlink" in fields and (fields["unlink"] is not True or len(fields) != 1):
        return {"error": "请单独提交解绑请求。"}, 400
    selected = fields.get("selectedUid")
    if "showAvatar" in fields and type(fields["showAvatar"]) is not bool:
        return {"error": "头像设置需要布尔值。"}, 400
    active = db.execute(
        """SELECT u.id FROM site_users u JOIN site_sessions s ON s.user_id=u.id
           WHERE u.id=%s AND s.token_hash=%s AND s.expires_at>clock_timestamp()
           FOR UPDATE OF u FOR SHARE OF s""",
        (owner, session),
    ).fetchone()
    if not active:
        return {"error": "当前账号已变更，请刷新页面。", "code": "account_changed"}, 409
    if selected is not None and (
        not isinstance(selected, str)
        or not re.fullmatch("[1-9][0-9]{0,19}", selected)
        or not any(
            item["uid"] == selected for item in _profiles(db, [owner], avatars=False)
        )
    ):
        return {"error": "请选择当前账号下可用的资料。"}, 400
    change = "selectedUid" in fields or "unlink" in fields
    db.execute(
        """UPDATE site_users
           SET profile_x_uid=CASE WHEN %s THEN %s ELSE profile_x_uid END,
               profile_x_unlinked=CASE WHEN %s THEN %s ELSE profile_x_unlinked END,
               show_x_avatar=coalesce(%s,show_x_avatar)
           WHERE id=%s""",
        (change, selected, change, "unlink" in fields, fields.get("showAvatar"), owner),
    )
    return settings(db, owner)

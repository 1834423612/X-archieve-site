"""Source observations never change archive visibility or trigger deletion."""


def record_failure(db, job, exc):
    p = job["payload"]
    if p.get("source") != "fxembed":
        return
    code = getattr(exc, "code", "")
    status = getattr(exc, "status", None)
    if job["job_type"] == "timeline":
        reason = {
            "profile_suspended": "suspended",
            "profile_protected": "protected",
        }.get(code)
        if not reason:
            # A failed timeline URL (including a 404 cursor) is not proof
            # about the underlying account.
            return
        handle = p["handle"].lower()
        uid = (
            getattr(exc, "remote_uid", None) or p.get("anchorUserId") or p.get("userId")
        )
        db.execute(
            """INSERT INTO remote_accounts(handle,user_id,reason)
            SELECT handle,user_id,%s FROM targets WHERE handle=%s AND state<>'disabled'
              AND (%s::text IS NULL OR user_id IS NULL OR user_id=%s)
            ON CONFLICT(handle) DO UPDATE SET user_id=excluded.user_id,reason=excluded.reason,
                observed_at=clock_timestamp(),resolved_at=NULL""",
            (reason, handle, uid, uid),
        )
    elif job["job_type"] == "status":
        reason = {"post_deleted": "deleted", "post_restricted": "restricted"}.get(code)
        if not reason and status in (404, 410):
            reason = "unavailable"
        if not reason:
            return
        scope = p.get("scope", str(job["job_id"])) + ":fxembed"
        db.execute(
            """INSERT INTO remote_posts(post_id,reason)
            SELECT post_id,%s FROM posts WHERE post_id=%s AND NOT is_stub
              AND selected_version_id IS NOT NULL AND NOT EXISTS(
                SELECT FROM source_progress WHERE scope=%s AND (endpoint IS NOT NULL OR pages>0 OR cursor IS NOT NULL))
              AND NOT EXISTS(SELECT FROM exclusions WHERE post_id=%s)
            ON CONFLICT(post_id) DO UPDATE SET
              reason=CASE WHEN excluded.reason='unavailable' AND remote_posts.resolved_at IS NULL
                   THEN remote_posts.reason ELSE excluded.reason END,
              observed_at=clock_timestamp(),resolved_at=NULL""",
            (reason, p["id"], scope, p["id"]),
        )


def record_success(db, job, items, profile):
    p = job["payload"]
    if p.get("source") != "fxembed":
        return
    originals = [
        item
        for item in items
        if not item.get("_context") and item.get("kind") != "repost"
    ]
    ids = [
        item["id"]
        for item in originals
        if item.get("complete", True)
        and (item.get("text") or item.get("media") or item.get("article"))
    ]
    if ids:
        db.execute(
            "UPDATE remote_posts SET resolved_at=clock_timestamp() WHERE resolved_at IS NULL AND post_id=ANY(%s)",
            (ids,),
        )
    if job["job_type"] != "timeline":
        return
    uid = (profile or {}).get("id") or p.get("anchorUserId") or p.get("userId")
    if not uid or not (
        profile or any((i.get("author") or {}).get("id") == uid for i in originals)
    ):
        return
    db.execute(
        """UPDATE remote_accounts SET resolved_at=clock_timestamp()
        WHERE handle=%s AND (user_id IS NULL OR user_id=%s) AND resolved_at IS NULL""",
        (p["handle"].lower(), uid),
    )

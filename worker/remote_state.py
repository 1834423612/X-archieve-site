"""Source observations never change archive visibility or trigger deletion."""

import re

from .ingest import handle as validate_handle
from .ingest import identifier

POST_REASONS = {
    "deleted": "deleted",
    "private": "restricted",
    "blocked": "restricted",
    "protected": "restricted",
    "login_required": "restricted",
    "restricted": "restricted",
    "suspended": "restricted",
    "unavailable": "unavailable",
}


def mark_protected(db, uid, handle):
    """Keep explicit account privacy independent of post availability."""
    db.execute(
        """INSERT INTO protected_authors(user_id,handle) VALUES (%s,%s)
           ON CONFLICT(user_id) DO UPDATE SET handle=excluded.handle,
              observed_at=clock_timestamp()""",
        (identifier(uid), validate_handle(handle).lower()),
    )


def _note_post(db, pid, evidence, scope=None):
    reason = POST_REASONS.get(evidence)
    if not reason or not pid:
        return
    # A single post (including a quoted tombstone) provides evidence about
    # that post only. Never infer the account's current status from it.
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
        (reason, pid, scope, pid),
    )


def record_failure(db, job, exc):
    p = job["payload"]
    if p.get("source") != "fxembed":
        return
    code = str(getattr(exc, "code", ""))
    status = getattr(exc, "status", None)
    if code in (
        "profile_protected", "profile_login_required", "post_protected", "post_login_required"
    ):
        # Keep a verified identity with this observation, never infer a new
        # account target from a reply or change an existing target's owner.
        uid = getattr(exc, "remote_uid", None)
        if not isinstance(uid, str) or not re.fullmatch("[1-9][0-9]{0,31}", uid):
            uid = None
        db.execute(
            """UPDATE jobs SET payload=(payload-'privateUid') ||
               jsonb_strip_nulls(jsonb_build_object('privateUid',%s::text))
               WHERE job_id=%s AND job_type=%s""",
            (uid, job["job_id"], job["job_type"]),
        )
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
        if reason == "suspended" and (
            getattr(exc,"verified_handle",None) != handle or not getattr(exc,"remote_uid",None)
        ):
            return
        uid = (
            getattr(exc, "remote_uid", None) or p.get("anchorUserId") or p.get("userId")
        )
        observed = db.execute(
            """INSERT INTO remote_accounts(handle,user_id,reason)
            SELECT handle,coalesce(user_id,%s),%s FROM targets WHERE handle=%s AND state<>'disabled'
              AND (%s::text IS NULL OR user_id IS NULL OR user_id=%s)
            ON CONFLICT(handle) DO UPDATE SET user_id=excluded.user_id,reason=excluded.reason,
                observed_at=clock_timestamp(),resolved_at=NULL RETURNING user_id""",
            (uid, reason, handle, uid, uid),
        ).fetchone()
        if reason == "protected" and observed and observed["user_id"]:
            mark_protected(db, observed["user_id"], handle)
    elif job["job_type"] == "status":
        reason = code.removeprefix("post_") if code.startswith("post_") else None
        if not reason and status in (404, 410):
            reason = "unavailable"
        if not reason:
            return
        scope = p.get("scope", str(job["job_id"])) + ":fxembed"
        _note_post(db, p["id"], reason, scope)


def _profile_pin(db, uid, handle, profile, originals):
    """Missing fields mean unknown. Only an explicit empty pin list clears a pin."""
    owners = [
        (item.get("_evidence") or {}).get("author")
        for item in originals
        if (item.get("author") or {}).get("id") == uid
    ]
    for row in [profile, *owners]:
        if not isinstance(row, dict) or row.get("id") != uid:
            continue
        if str(row.get("screen_name", handle)).lower() != handle.lower():
            continue
        ids = row.get("pinned_tweet_ids_str")
        if ids == []:
            db.execute("DELETE FROM profile_pins WHERE user_id=%s", (uid,))
            return
        pid = (
            ids[0]
            if isinstance(ids, list) and len(ids) == 1
            else row.get("pinned_tweet_id")
        )
        if not isinstance(pid, str) or not re.fullmatch("[0-9]{1,32}", pid):
            continue
        db.execute(
            """INSERT INTO profile_pins(user_id,post_id)
               SELECT user_id,%s FROM users WHERE user_id=%s
               ON CONFLICT(user_id) DO UPDATE SET post_id=excluded.post_id,
               observed_at=clock_timestamp()""",
            (pid, uid),
        )
        return


def record_success(db, job, items, profile):
    p = job["payload"]
    if p.get("source") != "fxembed":
        return
    originals = [
        item
        for item in items
        if not item.get("_context") and item.get("kind") != "repost"
    ]
    for item in originals:
        if item.get("_quoteReason"):
            _note_post(db, item.get("quoteId"), item["_quoteReason"])
    ids = [
        item["id"]
        for item in originals
        if item.get("complete", True)
        and (item.get("text") or item.get("media") or item.get("article"))
    ]
    # A feed can replay stale rows long after a tombstone. Only a direct
    # complete observation of the focal post can reopen automated capture.
    if job["job_type"] == "status" and p.get("id") in ids:
        db.execute(
            """UPDATE remote_posts r SET resolved_at=clock_timestamp() FROM posts a
               WHERE r.resolved_at IS NULL AND r.post_id=%s AND a.post_id=r.post_id
                 AND a.author_user_id=%s""",
            (p["id"], next((i.get("author") or {}).get("id") for i in originals if i["id"] == p["id"])),
        )
    if job["job_type"] != "timeline":
        return
    uid = p.get("anchorUserId") or p.get("userId") or (profile or {}).get("id")
    if profile and profile.get("id") != uid:
        return
    if not uid or not (
        profile or any((i.get("author") or {}).get("id") == uid for i in originals)
    ):
        return
    _profile_pin(db, uid, p["handle"], profile, originals)
    # A normal page can still contain old public posts. Only an explicit flag
    # for this exact owner can lift or confirm the lock.
    handle = p["handle"].lower()
    owners = ((item.get("_evidence") or {}).get("author") for item in originals)
    public = False
    for owner in (profile, *owners):
        if not isinstance(owner, dict) or owner.get("id") != uid:
            continue
        if str(owner.get("screen_name", handle)).lower() != handle:
            continue
        if owner.get("protected") is True:
            mark_protected(db, uid, handle)
            break
        if owner.get("protected") is False:
            db.execute("DELETE FROM protected_authors WHERE user_id=%s", (uid,))
            public = True
            break
    db.execute(
        """UPDATE remote_accounts SET resolved_at=clock_timestamp()
        WHERE handle=%s AND (user_id IS NULL OR user_id=%s) AND resolved_at IS NULL
          AND (reason<>'protected' OR %s)
          AND (reason<>'suspended' OR NOT EXISTS (SELECT FROM targets t
               WHERE t.handle=remote_accounts.handle AND t.state='disabled'))""",
        (handle, uid, public),
    )

"""Capture choices apply only to new jobs. The source cursor always sees the full page."""

import re
from threading import BoundedSemaphore

import urllib3

from . import fx_profile, ingest, provider_limit, public_sources, sources

KINDS = ("original", "reply", "repost")
SECTIONS = ("profile", "statuses", "replies", "articles", "media", "reposts")
_preview_slots = BoundedSemaphore(2)


def policies(items, submitted):
    if submitted is None:
        return {}
    if not isinstance(submitted, list) or len(submitted) != len(items):
        raise ValueError("抓取选项和提交的条目不匹配。")
    choices = {}
    for item, options in zip(items, submitted):
        allowed = {*KINDS, "comments", "scheduled"} if item[0] == "handle" else {"comments"}
        if (
            not isinstance(options, dict)
            or not options.keys() <= allowed
            or any(type(value) is not bool for value in options.values())
        ):
            raise ValueError("抓取选项无效。")
        if item[0] == "handle" and not any(options.get(k, True) for k in KINDS):
            raise ValueError("每个账号至少选择一种帖子类型。")
        policy = {key: False for key, enabled in options.items() if not enabled}
        if choices.setdefault(item, policy) != policy:
            raise ValueError("同一条目不能同时使用不同的抓取选项。")
    return choices


def content_changed(before, after):
    """Changing the timer never invalidates a running page or a session grant."""
    return any(before.get(k, True) != after.get(k, True) for k in (*KINDS, "comments"))


def selected(items, policy):
    if not any(policy.get(key) is False for key in KINDS):
        return items
    result = []
    include = False
    for item in items:
        if item.get("_contextKinds"):
            include = any(policy.get(k, True) for k in item["_contextKinds"])
        elif not item.get("_context"):
            kind = item.get("kind", "original")
            include = policy.get(kind, True)
        if include:
            result.append(item)
    return result


def existing(db, kind, target):
    where = (
        "lower(a.handle)=%s"
        if kind == "handle"
        else (
            "a.id=(SELECT author_user_id FROM posts WHERE post_id=%s AND NOT is_stub)"
        )
    )
    return db.execute(
        """SELECT a.id,a.handle,a.name,a.profile,profile_media(a.id,'avatar') avatar
           FROM current_authors a WHERE """
        + where
        + " LIMIT 1",
        (target,),
    ).fetchone()


def related_authors(db, post_ids):
    """Resolve the visible saved posts in one query, before asking a provider."""
    return {
        row.pop("post_id"): row
        for row in db.execute(
            """WITH matched AS MATERIALIZED (
                   SELECT post_id,author_user_id FROM posts WHERE post_id=ANY(%s) AND NOT is_stub
               ), authors AS MATERIALIZED (
                   SELECT a.id,a.handle,a.name,a.profile,profile_media(a.id,'avatar') avatar
                   FROM current_authors a WHERE a.id IN (SELECT author_user_id FROM matched)
               )
               SELECT p.post_id,a.* FROM matched p JOIN authors a ON a.id=p.author_user_id""",
            (post_ids,),
        )
    }


def preview_readers(db, kind, target):
    # Unresolved or private subjects must not reach the public reader pool.
    if not db.execute(
        """SELECT 1 AS allowed FROM (SELECT %s::text AS handle,%s::text AS id) subject
           WHERE public_hold_until(jsonb_build_object('source','fxembed','handle',handle,'id',id)) IS NULL
             AND (handle IS NULL OR (
                 NOT EXISTS (SELECT FROM protected_authors WHERE handle=subject.handle)
                 AND NOT EXISTS (SELECT FROM remote_accounts WHERE handle=subject.handle AND resolved_at IS NULL)
                 AND NOT EXISTS (SELECT FROM private_fx_runs r WHERE r.subject=subject.handle AND r.kind='timeline')))
             AND (id IS NULL OR (NOT public_post_locked(id,(SELECT author_user_id FROM posts WHERE post_id=id))
                 AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=id)
                 AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=id AND resolved_at IS NULL)))""",
        (target if kind == "handle" else None, None if kind == "handle" else target),
    ).fetchone():
        return ()
    try:
        return public_sources.available(db, "profile" if kind == "handle" else "status")
    except provider_limit.Waiting:
        return ()


def preview(kind, target, readers):
    # Do not hold a reader connection or allow unbounded upstream fan-out.
    if not readers or not _preview_slots.acquire(blocking=False):
        return None
    try:
        def read(provider):
            if kind != "handle":
                return sources.single_public_status(target, secondary=provider == provider_limit.MIRROR)[0]["author"]
            if provider == provider_limit.OFFICIAL:
                profile = sources.public_profile(target, official_only=True)
            else:
                profile = sources.public_profile(target, secondary_only=provider == provider_limit.MIRROR)
            author = ingest.profile_author(target, profile)
            author["profile"] = fx_profile.reader_profile(profile)
            return author

        with provider_limit.monitor():
            subject = {"handle": target} if kind == "handle" else {"id": target}
            author = public_sources.read_head(readers, read, subject=subject)
        if not author:
            return None
        avatar = author.pop("avatar", None)
        if isinstance(avatar, str) and re.fullmatch(
            r"https://pbs\.twimg\.com/profile_images/[0-9]+/[\w.-]+", avatar
        ):
            author["previewAvatar"] = avatar
        return {
            key: author[key]
            for key in ("name", "handle", "previewAvatar", "profile")
            if key in author
        }
    except (
        provider_limit.Waiting,
        sources.SourceError,
        sources.UpstreamError,
        OSError,
        urllib3.exceptions.HTTPError,
        ValueError,
    ):
        return None
    finally:
        _preview_slots.release()

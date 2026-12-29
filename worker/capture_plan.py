"""Capture choices apply only to new jobs. The source cursor always sees the full page."""

import re
from threading import BoundedSemaphore

import urllib3

from . import fx_profile, ingest, provider_limit, sources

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
        allowed = {*KINDS, "comments"} if item[0] == "handle" else {"comments"}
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


def selected(items, policy):
    if not any(policy.get(key) is False for key in KINDS):
        return items
    result = []
    include = False
    for item in items:
        if not item.get("_context"):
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


def preview(kind, target):
    # Do not hold a reader connection or allow unbounded upstream fan-out.
    if not _preview_slots.acquire(blocking=False):
        return None
    try:
        with provider_limit.monitor():
            if kind == "handle":
                profile = sources.public_profile(target, official_only=True)
                author = ingest.profile_author(target, profile)
                author["profile"] = fx_profile.reader_profile(profile)
            else:
                author = sources.single_public_status(target)[0]["author"]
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

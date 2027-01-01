"""Shared scope for account listings. Source cursors always see the complete page."""

import re
from threading import BoundedSemaphore

import urllib3

from . import fx_profile, ingest, provider_limit, public_sources, route_health, sources

POST_KINDS = ("original", "reply", "repost")
KINDS = (*POST_KINDS, "article")
SECTIONS = ("profile", "statuses", "replies", "articles", "media", "reposts")
_preview_slots = BoundedSemaphore(2)


def enabled(policy, kind):
    # Before the separate switch, long-form posts inherited the originals switch.
    return policy.get(kind, policy.get("original", True) if kind == "article" else True)


def article_only(policy):
    return enabled(policy, "article") and not any(enabled(policy, kind) for kind in POST_KINDS)


def initial_listing(policy):
    """Choose the first listing for a verified owner on any reader."""
    if article_only(policy):
        return "articles"
    return "replies" if enabled(policy, "reply") else "statuses"


def has_article(item):
    return bool(item.get("article") or (item.get("_evidence") or {}).get("article"))


def listing_allowed(policy, route):
    return enabled(policy, "article") if route == "articles" else not article_only(policy)


def retire_disabled(db, name, policy):
    """Fence obsolete cursors. A replacement head always gets a new scope."""
    if not article_only(policy) and enabled(policy, "article"):
        return
    db.execute(
        """WITH retired AS (
              UPDATE jobs SET state='succeeded',lease_owner=NULL,lease_until=NULL,lease_token=lease_token+1,
                payload=payload||'{"retiredReason":"capture_scope_changed"}'::jsonb,
                updated_at=clock_timestamp(),last_error_code=NULL
              WHERE job_type='timeline' AND payload->>'handle'=%s AND payload->>'source'='fxembed'
                AND state IN ('ready','leased','paused','dead_letter')
                AND (state IN ('ready','leased') OR (payload ? 'recoveryRoute'
                     AND coalesce(last_error_code,'') NOT IN ('manual_pause','profile_protected','sources_forbidden')))
                AND NOT payload ?| ARRAY['privateUid','mark','loginRequired','requiresLogin','publicReview']
                AND NOT starts_with(dedupe_key,'enrich:')
                AND payload ? 'profileRoute'
                AND (payload->>'profileRoute'='articles')<>%s
              RETURNING payload
           )
           UPDATE targets SET state='ready',next_sync=now()
             WHERE handle=%s AND state='syncing'
               AND EXISTS (SELECT FROM retired WHERE NOT payload ? 'backlog')""",
        (name, article_only(policy), name),
    )


def policies(items, submitted):
    if submitted is None:
        return {}
    if not isinstance(submitted, list) or len(submitted) != len(items):
        raise ValueError("抓取选项和提交的条目不匹配。")
    choices = {}
    for item, options in zip(items, submitted, strict=True):
        allowed = {*KINDS, "comments", "scheduled"} if item[0] == "handle" else {"comments"}
        if (
            not isinstance(options, dict)
            or not options.keys() <= allowed
            or any(type(value) is not bool for value in options.values())
        ):
            raise ValueError("抓取选项无效。")
        if item[0] == "handle" and not any(enabled(options, k) for k in KINDS):
            raise ValueError("每个账号至少选择一种帖子类型。")
        policy = {key: False for key, enabled in options.items() if not enabled}
        if options.get("original") is False and options.get("article") is True:
            policy["article"] = True
        if choices.setdefault(item, policy) != policy:
            raise ValueError("同一条目不能同时使用不同的抓取选项。")
    return choices


def content_changed(before, after):
    """Changing the timer never invalidates a running page or a session grant."""
    return any(enabled(before, k) != enabled(after, k) for k in (*KINDS, "comments"))


def selected(items, policy):
    if not any(policy.get(key) is False for key in KINDS):
        return items
    result = []
    include = False
    for item in items:
        long_form = has_article(item) or has_article(item.get("_original") or {})
        if item.get("_contextKinds"):
            include = any(enabled(policy, k) for k in item["_contextKinds"])
        elif not item.get("_context"):
            kind = item.get("kind", "original")
            include = enabled(policy, "article" if kind == "original" and long_form else kind)
        if long_form and not enabled(policy, "article"):
            include = False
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
    return public_sources.optional_readers(db, "profile" if kind == "handle" else "status")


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
            author = public_sources.read_head(
                readers, read, operation="profile" if kind == "handle" else "status", subject=subject, optional=True,
            )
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
        route_health.Cooling,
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

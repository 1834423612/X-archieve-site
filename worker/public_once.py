"""One manual public read, independent of timeline jobs, policies and checkpoints."""

import threading
from contextlib import contextmanager

from . import (
    ingest,
    jobs,
    pool_client,
    provider_limit,
    public_sources,
    route_health,
    sources,
)
from .capture_plan import SECTIONS
from .database import connect
from .sources import SourceError

_active = set()
_lock = threading.Lock()


@contextmanager
def _slot(name):
    with _lock:
        if name in _active or len(_active) >= 2:
            raise SourceError("Manual reader busy", "manual_busy")
        _active.add(name)
    try:
        yield
    finally:
        with _lock:
            _active.remove(name)


def _subject(db, name, expected, authorize, *, before_read=True):
    if authorize:
        authorize(db)
    row = db.execute(
        """SELECT t.handle,t.user_id,t.source,a.handle AS current_handle,
                  public_post_locked(NULL,subject.uid) OR a.profile->>'protected'='true'
                  OR EXISTS (SELECT FROM remote_accounts r WHERE r.handle=%s
                             AND r.reason='protected' AND r.resolved_at IS NULL)
                  OR EXISTS (SELECT FROM protected_authors p WHERE p.handle=%s)
                  OR EXISTS (SELECT FROM private_fx_runs r WHERE r.target_uid=subject.uid
                             OR (r.subject=%s AND r.kind='timeline')) AS restricted,
                  public_hold_until(jsonb_build_object('source','fxembed','handle',%s::text,
                                                       'userId',subject.uid)) AS until
           FROM (SELECT %s::text AS handle) input LEFT JOIN targets t USING(handle)
           CROSS JOIN LATERAL (SELECT coalesce(t.user_id,%s::text) AS uid) subject
           LEFT JOIN current_authors a ON a.id=subject.uid""",
        (name, name, name, name, name, expected),
    ).fetchone()
    uid = row["user_id"] or expected
    if (
        (not row["handle"] and not row["current_handle"])
        or (row["handle"] and row["source"] != "fxembed")
        or (expected and uid != expected)
        or (row["current_handle"] and row["current_handle"].lower() != name)
    ):
        raise SourceError("Account identity changed", "profile_mismatch")
    if row["restricted"]:
        raise SourceError("Private account requires explicit consent", "profile_protected")
    if before_read and row["until"]:
        raise provider_limit.Waiting(row["until"])
    # A login requirement may be known from the last manual task even
    # before a UID or protected-author record exists.
    blocked = db.execute(
        """SELECT last_error_code,payload ?| ARRAY['privateUid','loginRequired','requiresLogin'] AS private
           FROM jobs WHERE job_type='timeline' AND payload->>'source'='fxembed'
             AND payload->>'handle'=%s AND parent_job_id IS NULL
             AND NOT starts_with(dedupe_key,'enrich:')
             AND NOT payload ?| ARRAY['mark','recoveryRoute','replyQueue']
             AND payload->>'backlog' IS DISTINCT FROM 'true'
           ORDER BY updated_at DESC,job_id DESC LIMIT 1""",
        (name,),
    ).fetchone()
    if blocked and (
        blocked["private"]
        or blocked["last_error_code"] in ("profile_protected", "profile_login_required", "sources_forbidden")
    ):
        raise SourceError("Manual public access denied", "profile_login_required")
    return bool(row["handle"]), row["user_id"] if row["handle"] else uid


def _selected(items, section, name, uid):
    # Keep the owner's top-level events only. Quoted posts, reply parents,
    # and other people's replies must not become additional capture requests.
    posts = {}
    preview = False
    for item in jobs.owned_timeline(items, uid, with_replies=False):
        if item.get("_context"):
            continue
        owner = item.get("owner") or item["author"]
        if (owner.get("handle") or "").lower() != name:
            raise SourceError("Account handle changed", "profile_mismatch")
        if not pool_client.public_result(item):
            raise SourceError("Nonpublic timeline", "profile_protected")
        kind = item["kind"]
        article = (item.get("article") or "").strip()
        if (
            section == "articles"
            and kind == "original"
            and not article
            and (item.get("_evidence") or {}).get("article")
        ):
            preview = True
        if (
            (
                section == "statuses"
                and kind == "original"
                and not article
                and not (item.get("_evidence") or {}).get("article")
            )
            or (section == "replies" and kind == "reply")
            or (section == "articles" and kind == "original" and article)
            or (section == "media" and kind != "repost" and item.get("media"))
            or (section == "reposts" and kind == "repost")
        ):
            posts[item["id"]] = item
    if preview and not posts:
        raise SourceError("Only previews available", "article_preview")
    return posts


def _save_posts(db, posts, route, uid):
    if not posts:
        return 0
    eligible = db.execute(
        """SELECT item.id, EXISTS (SELECT FROM timeline_events e
                                   WHERE e.owner_user_id=%s AND e.displayed_post_id=item.id) AS known
           FROM unnest(%s::text[],%s::text[]) AS item(id,author)
           LEFT JOIN posts p ON p.post_id=item.id
           WHERE (p.author_user_id IS NULL OR p.author_user_id=item.author)
             AND NOT public_post_locked(item.id,item.author)
             AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=item.id)""",
        (uid, list(posts), [item["author"]["id"] for item in posts.values()]),
    ).fetchall()
    if eligible:
        ingest.ingest_page(
            db,
            {"posts": [posts[row["id"]] for row in eligible]},
            "fxembed",
            endpoint="fxembed-v2-profile-" + route,
            profile_ids={uid},
        )
    return sum(not row["known"] for row in eligible)


def _save_profile(db, name, profile, tracked):
    author = ingest.profile_author(name, profile)
    uid = author["id"]
    # Unlike an automatic refresh, an explicit read is allowed when
    # synchronization is disabled. Never create or reactivate a target.
    if tracked:
        db.execute("UPDATE targets SET user_id=%s WHERE handle=%s AND user_id IS NULL", (uid, name))
    ingest.observe_public_profile(db, author, profile)


def execute(handle, section, *, expected_uid=None, authorize=None):
    """Fetch one head. Never relay an upstream cursor or enqueue a retry."""
    name = ingest.handle(handle).lower()
    if section not in SECTIONS:
        raise ValueError("Unknown manual section")
    if expected_uid is not None:
        ingest.identifier(expected_uid)
    route = "statuses" if section == "reposts" else section
    with _slot(name), provider_limit.monitor(), route_health.monitor():
        with connect() as db:
            tracked, uid = _subject(db, name, expected_uid, authorize)
            readers = public_sources.available(db, "profile" if not uid else route)
        profile, items, cursor = None, [], None
        if section == "profile" or not uid:
            def read_profile(provider):
                if provider == provider_limit.OFFICIAL:
                    if uid and section == "profile":
                        return sources.check_bound_profile(name, uid)
                    return sources.refresh_profile(name, uid)
                return sources.public_profile(name, secondary_only=provider == provider_limit.MIRROR, prior_uid=uid)

            profile = public_sources.read_head(readers, read_profile, subject={"handle": name, "userId": uid})
            resolved = profile["id"]
            if (uid and resolved != uid) or (expected_uid and resolved != expected_uid):
                raise SourceError("Unexpected profile owner", "profile_mismatch")
            if not uid and section != "profile":
                # Recheck newly discovered UID restrictions before the list call.
                with connect() as db:
                    _subject(db, name, resolved, authorize)
                    readers = public_sources.available(db, route)
            uid = resolved
        if section != "profile":
            items, cursor = public_sources.read_head(
                readers,
                lambda provider: sources.fetch_page(
                    "fxembed", "timeline", "id:" + uid, None, profile=route,
                    secondary=provider != provider_limit.OFFICIAL,
                ),
                operation=route, subject={"handle": name, "userId": uid},
            )
        posts = _selected(items, section, name, uid)
        with connect() as db:
            # Match the private grant and role-change lock order.
            if authorize:
                authorize(db)
            ingest.guard(db)
            current, bound = _subject(db, name, uid, None, before_read=False)
            if current != tracked or (not bound and not profile):
                raise SourceError("Target changed during read", "profile_mismatch")
            if profile:
                _save_profile(db, name, profile, tracked)
            saved = 1 if section == "profile" else _save_posts(db, posts, route, uid)
        examined = 1 if section == "profile" else sum(not item.get("_context") for item in items)
        return {
            "authorId": uid,
            "section": section,
            "saved": saved,
            "examined": examined,
            "hasMore": bool(cursor),
            "more": bool(cursor),
            "result": "ok" if section == "profile" or posts else "empty",
        }

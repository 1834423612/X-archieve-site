"""Validate reposts under a single grant and link each event to the shared original."""

import re

from .evidence import is_recommendation
from .fx_profile import snapshot_profile
from .ingest import guard, handle, identifier, ingest_page, string
from .media import attach as attach_media
from .media import validated_url
from .sources import convert

# Only the older adapter put "转自 @..." into a wrapper. A genuinely
# unavailable original is never a reason to restart or request another page.
_LEGACY = """FROM private_fx_items i
    JOIN timeline_events e ON e.displayed_post_id=i.post_id
    JOIN posts w ON w.post_id=i.post_id AND w.author_user_id=e.owner_user_id
    JOIN post_versions v ON v.version_id=w.selected_version_id
    JOIN private_fx_progress progress ON progress.job_id=i.job_id AND progress.author_uid=e.owner_user_id
    WHERE progress.kind='timeline' AND e.event_kind='repost' AND e.source_event_id=e.displayed_post_id
      AND NOT w.is_stub AND starts_with(v.full_text,'转自 @')"""
PENDING = f"""CASE WHEN p.kind='timeline'
    AND NOT (p.parked ? 'legacy-reposts' OR p.other_mode #> '{{parked,legacy-reposts}}' IS NOT NULL)
    THEN (SELECT count(*) {_LEGACY} AND i.job_id=p.job_id) ELSE 0 END"""


def begin_repair(db, jid):
    """Revisit the previously scanned range once, only with a fresh opt-in."""
    row = db.execute(
        f"""SELECT {PENDING} AS remaining FROM private_fx_progress p
           WHERE job_id=%s AND include_reposts FOR UPDATE""",
        (jid,),
    ).fetchone()
    if not row or not row["remaining"]:
        return False
    reconcile(db, jid)
    return bool(
        db.execute(
            f"""UPDATE private_fx_progress p SET
           parked=parked||jsonb_build_object('legacy-reposts',jsonb_build_object(
                'listing',listing,'cursor',cursor,'seen',seen,'hasPosts',has_posts)),
           cursor=NULL,seen='{{}}',has_posts=false
           WHERE p.job_id=%s AND EXISTS (SELECT 1 {_LEGACY} AND i.job_id=p.job_id) RETURNING job_id""",
            (jid,),
        ).fetchone()
    )


def wrapper(row):
    # The caller has already matched both the outer user ID and the handle.
    # This owner-only placeholder is persisted only when the original is unavailable.
    author = row["author"]
    event = convert(
        {
            "type": "status",
            "id": row["id"],
            "created_timestamp": row.get("created_timestamp"),
            "author": {key: author.get(key) for key in ("id", "screen_name", "name", "protected")},
        },
        False,
        include_context=False,
    )[0]
    event.update(
        kind="repost",
        owner=event["author"],
        _ownerProfile=snapshot_profile(author, event["author"]["id"]),
        eventId=event["id"],
        eventAt=event["createdAt"],
        text="原帖不可用，仅保留转推记录。",
        complete=False,
    )
    event["_evidence"]["type"] = "repost"
    return event


def _preview(row):
    original = row.get("original")
    if not isinstance(original, dict) or is_recommendation(original):
        return None
    author = original.get("author")
    if (
        not isinstance(author, dict)
        or author.get("protected") is not False
        or is_recommendation(author)
        or original.get("reason")
        or author.get("reason")
    ):
        return None
    try:
        pid = identifier(original.get("id"))
        uid = identifier(author.get("id"))
        name = handle(author.get("screen_name"))
        text = string(original.get("text"), 25000) or ""
        avatar = author.get("avatar_url")
        if not isinstance(avatar, str) or not re.fullmatch(
            r"https://pbs\.twimg\.com/profile_images/[0-9]+/[a-zA-Z0-9_.-]+", avatar
        ):
            avatar = None
        created = original.get("created_timestamp")
        item = convert(
            {
                "type": "status",
                "id": pid,
                "text": text,
                "author": {
                    "id": uid,
                    "screen_name": name,
                    "protected": False,
                    "name": string(author.get("name"), 1024) or name,
                    "avatar_url": avatar,
                },
                "created_timestamp": created
                if type(created) is int and 0 < created < 253402300800
                else None,
                "media": original.get("media"),
                "poll": original.get("poll"),
            },
            False,
            include_context=False,
        )[0]
        media = item["media"]
        if pid == row["id"] or len(media) > 4 or not (text or media or item.get("poll")):
            return None
        for attachment in media:
            if attachment["url"]:
                validated_url(attachment["url"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return pid, uid, name, item


def attach(db, items, rows):
    """Resolve exclusions and existing event keys for the page under the ingest lock."""
    events = {item["id"]: item for item in items if item["kind"] == "repost"}
    if not events:
        return
    owner = next(iter(events.values()))["author"]["id"]
    # Do not redirect an event that already points to a different original.
    existing = db.execute(
        """SELECT source_event_id,displayed_post_id,event_kind FROM timeline_events
           WHERE owner_user_id=%s AND source_event_id=ANY(%s)""",
        (owner, list(events)),
    ).fetchall()
    prior = {row["source_event_id"]: row for row in existing}
    previews = {
        row["id"]: preview
        for row in rows
        if isinstance(row, dict)
        and row.get("type") == "repost"
        and row.get("id") in events
        and (preview := _preview(row))
    }
    post_ids = [preview[0] for preview in previews.values()]
    author_ids = [preview[1] for preview in previews.values()]
    handles = [preview[2] for preview in previews.values()]
    authors = {}
    ambiguous = {
        pid for pid, uid in zip(post_ids, author_ids) if authors.setdefault(pid, uid) != uid
    }
    allowed = db.execute(
        """SELECT rid FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[])
              AS candidate(rid,pid,uid,screen_name)
           WHERE NOT public_post_locked(pid,uid)
             AND NOT EXISTS (SELECT FROM exclusions WHERE post_id IN (pid,rid))
             AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=pid AND resolved_at IS NULL)
             AND NOT EXISTS (SELECT FROM posts WHERE post_id=pid AND author_user_id<>uid)
             AND NOT EXISTS (SELECT FROM targets WHERE state='disabled'
                 AND (user_id=uid OR (user_id IS NULL AND handle=lower(screen_name))))
             AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                 AND (user_id=uid OR (user_id IS NULL AND handle=lower(screen_name))))""",
        (list(previews), post_ids, author_ids, handles),
    )
    for row in allowed:
        rid = row["rid"]
        pid, _, _, original = previews[rid]
        known = prior.get(rid)
        if (
            pid in ambiguous
            or pid in events
            or (
                known
                and (
                    known["event_kind"] != "repost" or known["displayed_post_id"] not in (pid, rid)
                )
            )
        ):
            continue
        event = events[rid]
        original.update(kind="repost", owner=event["owner"], eventId=rid, eventAt=event["eventAt"])
        original["_ownerProfile"] = event["_ownerProfile"]
        if known and known["displayed_post_id"] == rid:
            original["_upgrade"] = True
        event["_original"] = original
    # An already linked event cannot be downgraded into an unrelated placeholder.
    items[:] = [
        item
        for item in items
        if item["id"] not in prior
        or item.get("_original")
        or prior[item["id"]]["event_kind"] != "repost"
    ]


def _local_matches(db, job_id):
    # Reconstruct a missing ID only from an exact X media entity. A handle,
    # shared image, identical caption or trailing short URL alone cannot do it.
    return db.execute(
        f"""WITH legacy AS MATERIALIZED (
            SELECT e.owner_user_id AS owner, e.source_event_id AS rid, e.event_at,
                   substring(v.full_text from '^转自 @([A-Za-z0-9_]+)') AS handle,
                   substring(rtrim(v.full_text) from '(https://t[.]co/[A-Za-z0-9]+)$') AS short,
                   jsonb_path_query_array(v.raw_post, '$.media[*].url') AS urls
            {_LEGACY} AND i.job_id=%s
              AND NOT EXISTS (SELECT FROM timeline_events other
                       WHERE other.displayed_post_id=i.post_id AND other.event_id<>e.event_id)
        ), candidates AS (
            SELECT DISTINCT l.owner,l.rid,l.event_at,x.post_id AS pid,x.author_user_id AS uid
            FROM legacy l
            JOIN media_variants m ON m.source_url=l.urls->>0
            JOIN media_slots a ON a.slot_id=m.slot_id AND a.slot_index=0
            JOIN post_versions pv ON pv.version_id=a.post_version_id AND pv.is_text_complete
            JOIN posts x ON x.post_id=pv.post_id AND x.selected_version_id=pv.version_id
            JOIN source_records s ON s.post_id=x.post_id AND s.response_id=pv.response_id
            JOIN raw_responses r ON r.response_id=s.response_id
            WHERE l.short IS NOT NULL AND l.rid<>x.post_id
              AND x.availability='available' AND NOT x.is_stub
              AND r.endpoint_name LIKE 'fxembed-v2-%%' AND s.provider='fxembed'
              AND s.body->>'id'=x.post_id AND s.body#>>'{{author,id}}'=x.author_user_id
              AND s.body#>'{{author,protected}}'='false'::jsonb
              AND lower(s.body#>>'{{author,screen_name}}')=lower(l.handle)
              AND jsonb_path_query_array(pv.raw_post,'$.media[*].url')=l.urls
              AND NOT public_post_locked(x.post_id,x.author_user_id)
              AND NOT EXISTS (SELECT FROM exclusions WHERE post_id IN (x.post_id,l.rid))
              AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=x.post_id AND resolved_at IS NULL)
              AND NOT EXISTS (SELECT FROM targets WHERE state='disabled'
                      AND (user_id=x.author_user_id OR (user_id IS NULL AND handle=lower(l.handle))))
              AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                      AND (user_id=x.author_user_id OR (user_id IS NULL AND handle=lower(l.handle))))
              AND EXISTS (
                  SELECT FROM jsonb_path_query(s.body,'$.raw_text.facets[*]') f
                  WHERE f->>'type'='media' AND f->>'original'=l.short
                    AND f->>'replacement' ~* ('^https://(twitter|x)[.]com/'||l.handle||
                          '/status/'||x.post_id||'/(photo|video)/[1-4]$')
              )
        ) SELECT * FROM candidates WHERE rid IN (
            SELECT rid FROM candidates GROUP BY rid HAVING count(*)=1
        )""",
        (job_id,),
    ).fetchall()


def reconcile(db, job_id):
    """Associate historical snapshots with already verified originals, with no X requests."""
    guard(db)
    matches = _local_matches(db, job_id)
    for start in range(0, len(matches), 100):
        references = [
            {
                "id": m["pid"],
                "author": {"id": m["uid"]},
                "complete": False,
                "eventId": m["rid"],
                "eventAt": m["event_at"].isoformat() if m["event_at"] else None,
                "owner": {"id": m["owner"]},
                "kind": "repost",
                "_upgrade": True,
            }
            for m in matches[start : start + 100]
        ]
        ingest_page(db, {"posts": references}, "fxembed", endpoint="fxembed-session")
        link(db, job_id, references[0]["owner"]["id"], references)
    return len(matches)


def _reuse_media(db, rids, pids):
    # A legacy snapshot may already have the exact signed-off archive object.
    # Carry over only matching slots and respect both hiding and media rules.
    pairs = db.execute(
        """WITH pairs AS (
            SELECT src.variant_id AS old_id, dst.variant_id AS new_id,src.object_sha256 AS sha,
                   dst.state='queued' AND src.state='verified' AND EXISTS (
                       SELECT FROM object_replicas r WHERE r.object_sha256=src.object_sha256
                         AND r.state='verified' AND NOT r.retired
                   ) AS reusable
            FROM unnest(%s::text[],%s::text[]) links(rid,pid)
            JOIN posts w ON w.post_id=links.rid
            JOIN posts p ON p.post_id=links.pid
            JOIN media_slots a ON a.post_version_id=w.selected_version_id
            JOIN media_slots b ON b.post_version_id=p.selected_version_id
                  AND a.role=b.role AND a.slot_index=b.slot_index AND a.media_kind=b.media_kind
            JOIN media_variants src ON src.slot_id=a.slot_id
            JOIN media_variants dst ON dst.slot_id=b.slot_id AND dst.source_url=src.source_url
                  AND dst.variant_key=src.variant_key
        ), hidden AS (
            INSERT INTO site_hidden_media(owner_id,variant_id)
            SELECT h.owner_id,p.new_id FROM pairs p JOIN site_hidden_media h ON h.variant_id=p.old_id
            ON CONFLICT DO NOTHING
        )
        SELECT new_id,min(sha) AS sha FROM pairs WHERE reusable GROUP BY new_id
        HAVING count(DISTINCT sha)=1""",
        (rids, pids),
    ).fetchall()
    for pair in pairs:
        if db.execute(
            """UPDATE jobs SET state='succeeded',updated_at=now()
               WHERE job_type='download' AND media_variant_id=%s AND state='ready'
               RETURNING job_id""",
            (pair["new_id"],),
        ).fetchone():
            attach_media(db, pair["new_id"], pair["sha"])


def _upgrade(db, owner, item):
    _upgrade_many(db, owner, [item])


def _upgrade_many(db, owner, items):
    # Preserve historical evidence and stable event IDs. Update a page in
    # one transaction without one network round trip per field per repost.
    rids, pids = [i["eventId"] for i in items], [i["id"] for i in items]
    links = "unnest(%s::text[],%s::text[]) AS links(rid,pid)"
    changed = db.execute(
        f"""UPDATE timeline_events e SET displayed_post_id=links.pid FROM {links}
           WHERE e.owner_user_id=%s AND e.event_kind='repost' AND e.source_event_id=links.rid
             AND e.displayed_post_id=e.source_event_id AND EXISTS (
               SELECT FROM private_fx_items i JOIN posts p USING(post_id)
               WHERE i.post_id=e.displayed_post_id AND p.author_user_id=e.owner_user_id)
             AND NOT EXISTS (SELECT FROM timeline_events t
                 WHERE t.displayed_post_id=e.displayed_post_id AND t.event_id<>e.event_id)
           RETURNING e.event_id""",
        (rids, pids, owner),
    ).fetchall()
    if len(changed) != len(items):
        raise ValueError("Conflicting repost event")
    _reuse_media(db, rids, pids)
    # A mark edit no longer takes the archive guard. Freeze the old rows
    # before copying them so a concurrent update cannot be silently dropped.
    db.execute("SELECT post_id FROM marks WHERE post_id=ANY(%s) FOR UPDATE", (rids,))
    db.execute(
        """INSERT INTO private_fx_reposts(job_id,event_id)
           SELECT i.job_id,e.event_id FROM timeline_events e JOIN private_fx_items i
           ON e.source_event_id=i.post_id WHERE e.event_id=ANY(%s) ON CONFLICT DO NOTHING""",
        ([r["event_id"] for r in changed],),
    )
    db.execute(
        f"""UPDATE marks m SET liked=m.liked OR prior.liked,
               bookmarked=m.bookmarked OR prior.bookmarked
           FROM (SELECT pid,bool_or(liked) liked,bool_or(bookmarked) bookmarked
                 FROM {links} JOIN marks ON post_id=rid GROUP BY pid) prior WHERE m.post_id=prior.pid""",
        (rids, pids),
    )
    db.execute(
        f"""INSERT INTO site_marks(owner_id,post_id,liked,bookmarked,hidden)
           SELECT owner_id,pid,bool_or(liked),bool_or(bookmarked),bool_or(hidden)
           FROM {links} JOIN site_marks ON post_id=rid GROUP BY owner_id,pid
           ON CONFLICT(owner_id,post_id) DO UPDATE SET liked=site_marks.liked OR excluded.liked,
           bookmarked=site_marks.bookmarked OR excluded.bookmarked,
           hidden=site_marks.hidden OR excluded.hidden""",
        (rids, pids),
    )
    db.execute(
        "UPDATE posts SET is_stub=true,selected_version_id=NULL WHERE post_id=ANY(%s)",
        (rids,),
    )


def link(db, job_id, owner, originals):
    """Count private events separately. The public body retains its own visibility."""
    if not originals:
        return
    if upgrades := [item for item in originals if item.get("_upgrade")]:
        _upgrade_many(db, owner, upgrades)
    db.execute(
        """INSERT INTO private_fx_reposts(job_id,event_id)
           SELECT %s,e.event_id FROM timeline_events e
           JOIN unnest(%s::text[],%s::text[]) AS links(rid,pid)
             ON e.source_event_id=links.rid AND e.displayed_post_id=links.pid
           WHERE e.owner_user_id=%s AND e.event_kind='repost' ON CONFLICT DO NOTHING""",
        (
            job_id,
            [i["eventId"] for i in originals],
            [i["id"] for i in originals],
            owner,
        ),
    )

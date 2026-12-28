"""Keep reposts under the authorized timeline. Never expand another author's archive."""

from .evidence import is_recommendation
from .ingest import handle, identifier, string
from .media import validated_url
from .sources import attachments, convert


def wrapper(row):
    # The caller has already matched both the outer user ID and the handle.
    # Build a minimal, independent observation. An embedded status is never
    # passed through the normal context, reply or source-record import paths.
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
        media = attachments(original, False)
        if pid == row["id"] or len(media) > 4 or not (text or media):
            return None
        for item in media:
            if item["url"]:
                validated_url(item["url"])
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return pid, uid, name, text, media


def attach(db, items, rows):
    """Resolve exclusions and existing event keys for the page under the ingest lock."""
    events = {item["id"]: item for item in items if item["kind"] == "repost"}
    if not events:
        return
    owner = next(iter(events.values()))["author"]["id"]
    # An older import may already represent the same event through its
    # original ID. Never repoint that event, or create an orphaned wrapper.
    collisions = db.execute(
        """SELECT source_event_id FROM timeline_events
           WHERE owner_user_id=%s AND source_event_id=ANY(%s)
             AND (event_kind<>'repost' OR displayed_post_id<>source_event_id)""",
        (owner, list(events)),
    ).fetchall()
    if collisions:
        known = {row["source_event_id"] for row in collisions}
        items[:] = [item for item in items if item["id"] not in known]
        for pid in known:
            events.pop(pid)
    previews = {
        row["id"]: preview
        for row in rows
        if isinstance(row, dict)
        and row.get("type") == "repost"
        and row.get("id") in events
        and (preview := _preview(row))
    }
    if not previews:
        return
    post_ids, author_ids, handles = zip(*(preview[:3] for preview in previews.values()))
    allowed = db.execute(
        """SELECT rid FROM unnest(%s::text[],%s::text[],%s::text[],%s::text[])
              AS candidate(rid,pid,uid,screen_name)
           WHERE NOT public_post_locked(pid,uid)
             AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=pid)
             AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=pid AND resolved_at IS NULL)
             AND NOT EXISTS (SELECT FROM posts WHERE post_id=pid AND author_user_id<>uid)
             AND NOT EXISTS (SELECT FROM targets WHERE state='disabled'
                 AND (user_id=uid OR (user_id IS NULL AND handle=lower(screen_name))))
             AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                 AND (user_id=uid OR (user_id IS NULL AND handle=lower(screen_name))))""",
        (list(previews), list(post_ids), list(author_ids), list(handles)),
    )
    for row in allowed:
        _, _, name, text, media = previews[row["rid"]]
        events[row["rid"]].update(
            text=("转自 @" + name + "\n" + text).rstrip(), media=media, complete=True
        )

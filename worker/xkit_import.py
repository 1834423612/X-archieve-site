"""Import existing muse-xkit timeline exports, including the CLI's trailing status line."""

import json
import re

from .evidence import sanitize
from .ingest import guard, handle, identifier, ingest_page
from .sources import convert, iso_time

CHANNELS = {
    "fxembed-statuses(with_replies=1)": "muse-xkit-fxembed",
    "rsshub-twitter-user": "muse-xkit-rsshub",
}


def decode_document(text):
    if not isinstance(text, str):
        raise ValueError("Expected a JSON file as text")
    text = text.lstrip("\ufeff").strip()
    data, end = json.JSONDecoder().raw_decode(text)
    tail = text[end:].strip()
    if tail:
        channel = data.get("channel") if isinstance(data, dict) else None
        if (
            not isinstance(channel, str)
            or channel not in CHANNELS
            or not re.fullmatch(
                r"\[xkit\] channel=" + re.escape(channel) + r" elapsed=\d+(?:\.\d+)?s", tail
            )
        ):
            raise ValueError("Unexpected text after JSON export")
    return data


def import_document(db, data):
    if isinstance(data, dict) and "xkitFile" in data:
        data = decode_document(data["xkitFile"])
    if not isinstance(data, dict) or "channel" not in data:
        return ingest_page(db, data)
    channel = data["channel"]
    if not isinstance(channel, str) or channel not in CHANNELS:
        raise ValueError("Unsupported muse-xkit export channel")
    target = handle(data.get("handle"))
    rows = data.get("posts")
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ValueError("Expected an export with up to 5000 posts")
    guard(db)
    counts = {"saved": 0, "excluded": 0}
    unidentified = 0
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("Invalid muse-xkit post")
        if channel == "rsshub-twitter-user" and row.get("id") in (None, ""):
            unidentified += 1
            continue
        pid = identifier(row.get("id"))
        if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
            counts["excluded"] += 1
            continue
        try:
            if channel == "rsshub-twitter-user":
                # RSS summaries include a handle but no stable X user ID.
                posts = [
                    {
                        "id": pid,
                        "author": None,
                        "text": row.get("text"),
                        "complete": False,
                        "createdAt": iso_time(row.get("created_at") or None),
                        "_evidence": sanitize(
                            {
                                "id": pid,
                                "text": row.get("text"),
                                "reportedHandle": target,
                                "created_at": row.get("created_at"),
                            }
                        ),
                    }
                ]
            else:
                posts = convert(row, False)
            result = ingest_page(db, {"posts": posts}, CHANNELS[channel])
        except (ValueError, AttributeError, KeyError, TypeError, OverflowError) as exc:
            raise ValueError(f"Invalid muse-xkit record for post {pid}") from exc
        for key in counts:
            counts[key] += result[key]
    return {**counts, "unidentified": unidentified}

"""A single, evidence-bound alternate rendition for damaged direct video."""

import re


class VideoValidationError(ValueError):
    """Persist only a fixed reason code. Never save decoder output or a URL."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def video_scope(url):
    if not isinstance(url, str) or len(url) > 2048:
        return None
    match = re.fullmatch(
        r"https://video[.]twimg[.]com/((?:ext_tw_video|amplify_video)/[1-9][0-9]{0,24})/"
        r"(?:[A-Za-z0-9_-][A-Za-z0-9._~-]*/)*[A-Za-z0-9_-][A-Za-z0-9._~-]*"
        r"(?:[?](?:tag=[0-9]{1,8}|v=[A-Za-z0-9_-]{1,8})"
        r"(?:&(?:tag=[0-9]{1,8}|v=[A-Za-z0-9_-]{1,8}))?)?",
        url,
    )
    return match[1] if match else None


def alternate_playlist(db, vid, primary):
    """Require one exact response, post, author, slot, MP4 and CDN namespace."""
    scope = video_scope(primary)
    if not scope or not primary.partition("?")[0].endswith(".mp4"):
        return None
    rows = db.execute(
        """SELECT sr.body->'media'->'all'->s.slot_index AS item
           FROM media_variants v JOIN media_slots s USING(slot_id)
           JOIN post_versions q ON q.version_id=s.post_version_id AND q.response_id=v.response_id
           JOIN posts p ON p.post_id=q.post_id AND p.selected_version_id=q.version_id
           JOIN source_records sr ON sr.response_id=v.response_id AND sr.post_id=p.post_id
           JOIN raw_responses rr ON rr.response_id=v.response_id
           WHERE v.variant_id=%s AND v.source_url=%s AND v.required_for_slot
             AND v.state IN ('queued','failed') AND v.object_sha256 IS NULL
             AND s.role='attachment' AND s.media_kind='video'
             AND q.raw_post->'media'->s.slot_index->>'url'=v.source_url
             AND sr.provider='fxembed' AND sr.body->>'id'=p.post_id
             AND sr.body#>>'{author,id}'=p.author_user_id
             AND p.availability='available' AND NOT p.is_stub
             AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
             AND (EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=p.post_id)
                  OR (rr.endpoint_name<>'fxembed-session'
                      AND NOT EXISTS (SELECT FROM protected_authors a WHERE a.user_id=p.author_user_id)
                      AND NOT EXISTS (SELECT FROM source_records e WHERE e.post_id=p.post_id
                                      AND e.body#>>'{author,protected}'='true')))
           LIMIT 2""",
        (vid, primary),
    ).fetchall()
    if len(rows) != 1 or not isinstance(rows[0]["item"], dict):
        return None
    item = rows[0]["item"]
    formats = item.get("formats")
    if item.get("type") != "video" or item.get("url") != primary or not isinstance(formats, list):
        return None
    if not all(isinstance(f, dict) and isinstance(f.get("url"), str) for f in formats):
        return None
    if sum(f["url"] == primary for f in formats) != 1:
        return None
    options = [f for f in formats if f.get("container") == "m3u8" or ".m3u8" in f["url"]]
    if len(options) != 1 or options[0].get("container") != "m3u8":
        return None
    url = options[0]["url"]
    if video_scope(url) == scope and url.partition("?")[0].endswith(".m3u8"):
        return url
    return None

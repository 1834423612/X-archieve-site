"""Transactional ingestion. Write transactions share a small, single-user archive guard."""

import hashlib
import json
import re
from contextlib import nullcontext
from datetime import datetime

from psycopg import Pipeline
from psycopg.types.json import Jsonb

from . import page_writes, polls
from .evidence import EVIDENCE_SOURCES, is_recommendation
from .fx_profile import biography, projection, snapshot_profile

LOCK = 735399401
# Highest priority until the first account listing or requested post is saved.
FIRST_CAPTURE = 40


def guard(db):
    page_writes.before_guard(db)
    db.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK,))


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,32}", value):
        raise ValueError("Platform IDs must be decimal strings")
    return value


def handle(value):
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", value):
        raise ValueError("Invalid account handle")
    return value


def string(value, limit=1000000):
    if value is not None and (not isinstance(value, str) or len(value) > limit or "\x00" in value):
        raise ValueError("Invalid text field")
    return value


def timestamp(value):
    if value is not None:
        parsed = datetime.fromisoformat(string(value, 80))
        if parsed.tzinfo is None:
            raise ValueError("Dates require a timezone")
        return parsed.isoformat()
    return None


def digest(data):
    return hashlib.sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def clean_author(item):
    if not isinstance(item, dict):
        raise ValueError("Missing author")
    return {
        "id": identifier(item.get("id")),
        "handle": handle(item["handle"]) if item.get("handle") else None,
        "name": string(item.get("name"), 1024),
        "bio": string(item.get("bio"), 10000),
        "avatar": string(item.get("avatar"), 4096),
        "banner": string(item.get("banner"), 4096),
    }


def normalize(item):
    if not isinstance(item, dict):
        raise ValueError("Expected a post")
    p = {
        "id": identifier(item.get("id")),
        "author": clean_author(item["author"]) if item.get("author") is not None else None,
        "text": string(item.get("text")),
        "article": string(item.get("article")),
        "createdAt": timestamp(item.get("createdAt")),
        "kind": item.get("kind", "original"),
        "complete": item.get("complete", True),
        "media": [],
    }
    if p["kind"] not in ("original", "reply", "repost") or type(p["complete"]) is not bool:
        raise ValueError("Invalid post kind or completeness")
    for key in ("quoteId", "replyTo", "eventId"):
        if item.get(key) is not None:
            p[key] = identifier(item[key])
    if p["kind"] == "repost" and not item.get("owner"):
        raise ValueError("Reposts require the timeline owner")
    if item.get("owner"):
        p["owner"] = clean_author(item["owner"])
    p["eventAt"] = timestamp(item.get("eventAt"))
    for key in ("liked", "bookmarked"):
        if key in item:
            if type(item[key]) is not bool:
                raise ValueError("Invalid collection flag")
            p[key] = item[key]
    if poll := polls.normalize(item.get("poll")):
        p["poll"] = poll
    media = item.get("media", [])
    if not isinstance(media, list) or len(media) > 100:
        raise ValueError("Invalid attachment list")
    for m in media:
        if not isinstance(m, dict) or m.get("kind") not in ("image", "video", "animated_gif", "audio"):
            raise ValueError("Invalid attachment")
        url = string(m.get("url"), 4096)
        if url and not url.startswith("https://"):
            raise ValueError("Media URLs require HTTPS")
        p["media"].append({"kind": m["kind"], "url": url, "alt": string(m.get("alt"), 10000)})
    return p


def profile_author(name, profile):
    """Project a verified public profile onto the same fields as post authors."""
    from .media import validated_url

    if (
        not isinstance(profile, dict)
        or profile.get("protected")
        or is_recommendation(profile)
        or handle(profile.get("screen_name")).lower() != handle(name).lower()
    ):
        raise ValueError("Profile owner unavailable or mismatched")

    def asset(url):
        if not isinstance(url, str) or not url or len(url) > 4096:
            return None
        try:
            validated_url(url)
        except ValueError:
            return None
        return url

    return clean_author(
        {
            "id": profile.get("id"),
            "handle": profile["screen_name"],
            "name": profile.get("name") or None,
            "bio": biography(profile),
            "avatar": asset(profile.get("avatar_url")),
            "banner": asset(profile.get("banner_url")),
        }
    )


def save_public_profile(db, name, profile):
    """Bind the verified profile under the caller's archive guard and job fence."""
    author = profile_author(name, profile)
    observe_public_profile(db, author, profile, bind=name.lower())


def observe_public_profile(db, author, profile, *, bind=None):
    """Only a scheduled read needs to bind an active target to this identity."""
    observed = _start_observation(
        db, "fxembed", "fxembed-v2-profile", "profile",
        target=(bind, author["id"]) if bind is not None else None,
    ).fetchone()
    if not observed:
        raise ValueError("Tracked account unavailable or identity changed")
    rid = observed["response_id"]
    upsert_author(db, author, rid, promote=True, raw_profile=snapshot_profile(profile, author["id"]))
    db.execute("UPDATE users SET fx_profile_checked_at=now() WHERE user_id=%s", (author["id"],))
    if profile.get("protected") is False:
        # A verified current profile can resolve a stale denial even if the
        # following timeline is cooling down. Keep the original observation.
        db.execute(
            """UPDATE remote_accounts SET resolved_at=clock_timestamp()
               WHERE handle=%s AND reason='suspended' AND resolved_at IS NULL
                 AND (user_id=%s OR user_id IS NULL)""",
            (author["handle"].lower(), author["id"]),
        )


def _merge_profile(previous, incoming):
    """SQL expressions below are constant column names. Only values are bound.

    FxEmbed returns partial About data in statuses and often only a badge for
    context authors. Preserve absent fields, but discard old badge details on
    revocation. Never merge the session-only projection into the public one.
    """
    return f"""({previous} || {incoming}
        || CASE WHEN {incoming} ? 'about_account' AND {previous} ? 'about_account'
                THEN jsonb_build_object('about_account',
                    ({previous}->'about_account') || ({incoming}->'about_account'))
                ELSE '{{}}'::jsonb END
        || CASE WHEN {incoming} #>> '{{verification,verified}}'='true'
                 AND {previous} #>> '{{verification,verified}}'='true'
                THEN jsonb_build_object('verification',
                    ({previous}->'verification') || ({incoming}->'verification'))
                ELSE '{{}}'::jsonb END)"""


_USER_UPSERT = f"""INSERT INTO users(user_id,source_created_at,fx_profile,fx_session_profile)
    VALUES (%s,%s,%s,%s) ON CONFLICT(user_id) DO UPDATE SET
    last_observed_at=now(),
    source_created_at=coalesce(users.source_created_at,excluded.source_created_at),
    fx_profile=CASE WHEN excluded.fx_profile IS NULL THEN users.fx_profile
        ELSE {_merge_profile("coalesce(users.fx_profile,'{}')", "excluded.fx_profile")} END,
    fx_session_profile=CASE
        WHEN excluded.fx_session_profile IS NOT NULL THEN
            {_merge_profile("coalesce(users.fx_session_profile,users.fx_profile,'{}')", "excluded.fx_session_profile")}
        WHEN excluded.fx_profile IS NOT NULL AND users.fx_session_profile IS NOT NULL THEN
            {_merge_profile("users.fx_session_profile", "excluded.fx_profile")}
        ELSE users.fx_session_profile END"""


def upsert_author(db, a, rid, *, promote=False, raw_profile=None, private=False, observed_at=None):
    uid = a["id"]
    raw = raw_profile or {}
    fields = projection(raw)
    # The public projection and the session-enriched one are both sparse.
    # A later timeline without about_account must retain the last observation.
    public = Jsonb(fields) if fields and not private else None
    session = Jsonb(fields) if fields and private else None
    db.execute(
        _USER_UPSERT,
        (uid, fields.get("joined"), public, session),
    )
    db.execute(
        f"""INSERT INTO user_snapshots(user_id,response_id,observed_at,handle,display_name,biography,
                  location_text,external_url,followers_count,following_count,source_post_count,raw_profile,private_profile)
           VALUES (%s,%s,coalesce(%s::timestamptz,now()),%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
           ON CONFLICT(user_id,response_id) DO UPDATE SET
               handle=coalesce(excluded.handle,user_snapshots.handle),
               display_name=coalesce(excluded.display_name,user_snapshots.display_name),
               biography=coalesce(excluded.biography,user_snapshots.biography),
               location_text=coalesce(excluded.location_text,user_snapshots.location_text),
               external_url=CASE WHEN excluded.raw_profile ? 'website' THEN excluded.external_url
                                 ELSE user_snapshots.external_url END,
               followers_count=coalesce(excluded.followers_count,user_snapshots.followers_count),
               following_count=coalesce(excluded.following_count,user_snapshots.following_count),
               source_post_count=coalesce(excluded.source_post_count,user_snapshots.source_post_count),
               raw_profile={_merge_profile("user_snapshots.raw_profile", "excluded.raw_profile")},
               private_profile=user_snapshots.private_profile OR excluded.private_profile""",
        (uid, rid, observed_at, a["handle"], a["name"], a["bio"], raw.get("location"),
         (raw.get("website") or {}).get("url"), raw.get("followers"), raw.get("following"),
         raw.get("statuses"), Jsonb(raw), private),
    )
    for role in ("avatar", "banner"):
        url = a.get(role)
        if not url:
            continue
        if not url.startswith("https://"):
            raise ValueError("Invalid profile media URL")
        priority = 5 if role == "avatar" else 10
        # A previous observation as a commenter may already own this URL.
        # Reuse that job without dropping its retry delay or reviving a lease.
        # Pass generated IDs directly through the CTE. Fetching a slot/variant
        # here would drain the ingest pipeline for every avatar and banner.
        db.execute(
            """WITH matched AS (
                   UPDATE profile_assets SET last_response_id=%s
                   WHERE user_id=%s AND role=%s AND source_url=%s RETURNING slot_id
               ), promoted AS (
                   UPDATE jobs j SET priority=%s
                   FROM matched m JOIN media_variants v USING(slot_id)
                   WHERE %s AND v.variant_key='playback' AND v.state IN ('queued','failed')
                     AND j.job_type='download' AND j.dedupe_key=v.variant_id::text
                     AND j.media_variant_id=v.variant_id AND j.state='ready' AND j.priority=100
               ), slot AS (
                   INSERT INTO media_slots(user_snapshot_id,slot_index,role,media_kind)
                   SELECT snapshot_id,(SELECT count(*)::int FROM profile_assets WHERE user_id=%s AND role=%s),%s,'image'
                   FROM user_snapshots WHERE user_id=%s AND response_id=%s
                   AND NOT EXISTS (SELECT FROM matched) RETURNING slot_id
               ), asset AS (
                   INSERT INTO profile_assets SELECT %s,%s,%s,slot_id,%s FROM slot RETURNING slot_id
               ), variant AS (
                   INSERT INTO media_variants(slot_id,variant_key,response_id,source_url,source_url_observed_at)
                   SELECT slot_id,'playback',%s,%s,now() FROM asset RETURNING variant_id
               )
               INSERT INTO jobs(job_type,dedupe_key,payload,media_variant_id,priority)
               SELECT 'download',variant_id::text,%s,variant_id,%s FROM variant""",
            (rid, uid, role, url, priority, promote, uid, role, role, uid, rid,
             uid, role, url, rid, rid, url, Jsonb({"profile": uid}), priority),
        )
    if a["handle"]:
        db.execute(
            """WITH refreshed AS (
                   UPDATE handle_history SET last_observed_at=clock_timestamp(),last_response_id=%s
                   WHERE user_id=%s AND superseded_observed_at IS NULL AND normalized_handle=lower(%s)
                   RETURNING history_id
               ), closed AS (
                   UPDATE handle_history SET superseded_observed_at=clock_timestamp()
                   WHERE user_id=%s AND superseded_observed_at IS NULL AND NOT EXISTS (SELECT FROM refreshed)
               )
               INSERT INTO handle_history(user_id,handle,first_observed_at,last_observed_at,first_response_id,last_response_id)
               SELECT %s,%s,clock_timestamp(),clock_timestamp(),%s,%s WHERE NOT EXISTS (SELECT FROM refreshed)""",
            (rid, uid, a["handle"], uid, uid, a["handle"], rid, rid),
        )


def queue(db, job, key, payload, variant=None, *, priority=100):
    db.execute(
        """INSERT INTO jobs(job_type,dedupe_key,payload,media_variant_id,priority) VALUES (%s,%s,%s,%s,%s)
                  ON CONFLICT(job_type,dedupe_key) DO NOTHING""",
        (job, key, Jsonb(payload), variant, priority),
    )


def observe_author(db, author, rid, authors, profile_ids):
    # New logical backups include the complete observation sequence separately.
    # Replaying every post as a new profile would invent changes and dates.
    if authors is None:
        if author:
            db.execute("INSERT INTO users(user_id) VALUES (%s) ON CONFLICT DO NOTHING", (author["id"],))
        return
    # Only consecutive identical observations for this user are redundant.
    # A -> B -> A must still produce three entries in handle history.
    if author and authors.get(author["id"]) != author:
        upsert_author(
            db, author, rid, promote=profile_ids is not None and author["id"] in profile_ids,
            raw_profile=author.get("_profile"), private=author.get("_private", False),
        )
        authors[author["id"]] = author


def save_post(db, p, rid, authors, selected, profile_ids):
    pid = p["id"]
    author = p["author"]
    observe_author(db, author, rid, authors, profile_ids)
    date = p["createdAt"]
    db.execute(
        """INSERT INTO posts(post_id,author_user_id,source_created_at,source_created_at_provenance,is_stub,availability)
                  VALUES (%s,%s,%s,%s,false,'available') ON CONFLICT(post_id) DO UPDATE SET is_stub=false,availability='available',
                  availability_checked_at=CASE WHEN NOT posts.is_stub THEN posts.availability_checked_at END,
                  availability_evidence_response_id=CASE WHEN NOT posts.is_stub THEN posts.availability_evidence_response_id END,
                  author_user_id=coalesce(posts.author_user_id,excluded.author_user_id),last_observed_at=now(),
                  source_created_at=coalesce(posts.source_created_at,excluded.source_created_at),
                  source_created_at_provenance=CASE WHEN posts.source_created_at IS NULL THEN excluded.source_created_at_provenance ELSE posts.source_created_at_provenance END""",
        (pid, author["id"] if author else None, date, "reported" if date else "unknown"),
    )
    content = {k: p[k] for k in ("text", "article", "media", "complete")}
    current = selected.get(pid)
    if current:
        if not content["media"]:
            content["media"] = current.get("media", [])
        if not content["article"]:
            content["article"] = current.get("article")
        if not (content["text"] or "").strip():
            content["text"] = current.get("text")
    # Apply sparse refreshes in input order, including repeated IDs in a batch.
    fewer_media = current and sum(bool(m.get("url")) for m in content["media"]) < sum(
        bool(m.get("url")) for m in current.get("media", [])
    )
    select = not current or not current["complete"] or (p["complete"] and not fewer_media)
    content_hash = digest(content)
    poll = polls.merge((current or {}).get("poll"), p.get("poll"))
    if select:
        selected[pid] = dict(content, poll=poll)
    # Replay observations without manufacturing dead versions or attachment
    # rows. The archive guard serializes writers. Existing slots still feed
    # variant repair, and a different version can still become the selection.
    db.execute(
        """WITH prior AS (
               SELECT post_id,version_id,raw_post FROM post_versions
               WHERE post_id=%s AND content_sha256=%s
           ), written AS (
               INSERT INTO post_versions(post_id,response_id,observed_at,content_sha256,normalizer_version,
                                         full_text,is_text_complete,rich_text,raw_post)
               SELECT %s,%s,now(),%s,'1',%s,%s,%s,%s WHERE NOT EXISTS (SELECT FROM prior)
               ON CONFLICT(post_id,content_sha256) DO UPDATE SET post_id=excluded.post_id
               RETURNING post_id,version_id,raw_post
           ), saved AS (
               SELECT * FROM prior UNION ALL SELECT * FROM written
           ), chosen AS (
               UPDATE posts p SET selected_version_id=s.version_id
               FROM saved s WHERE p.post_id=s.post_id AND %s AND p.selected_version_id IS DISTINCT FROM s.version_id
           ), existing AS (
               SELECT m.slot_id,m.slot_index FROM saved s
               JOIN media_slots m ON m.post_version_id=s.version_id AND m.role='attachment'
               WHERE m.slot_index<jsonb_array_length(s.raw_post->'media')
           ), allocated AS (
               INSERT INTO media_slots(post_version_id,slot_index,role,media_kind,alt_text)
               SELECT version_id,idx-1,'attachment',item->>'kind',item->>'alt'
               FROM saved, jsonb_array_elements(raw_post->'media') WITH ORDINALITY AS m(item,idx)
               WHERE NOT EXISTS (SELECT FROM existing WHERE slot_index=idx-1)
               ON CONFLICT(post_version_id,role,slot_index) WHERE post_version_id IS NOT NULL
               DO UPDATE SET slot_index=excluded.slot_index RETURNING slot_id,slot_index
           ), slots AS (
               SELECT * FROM existing UNION ALL SELECT * FROM allocated
           ), variants AS (
               INSERT INTO media_variants(slot_id,variant_key,response_id,source_url,source_url_observed_at,state)
               SELECT slot_id,'playback',%s,url,now(),
                      CASE WHEN coalesce(url,'')='' THEN 'unavailable' ELSE 'queued' END
               FROM (SELECT slot_id,raw_post->'media'->slot_index->>'url' AS url FROM slots,saved) media
               ON CONFLICT(slot_id,variant_key) DO NOTHING RETURNING variant_id,state
           )
           INSERT INTO jobs(job_type,dedupe_key,payload,media_variant_id)
           SELECT 'download',variant_id::text,%s,variant_id FROM variants WHERE state='queued'
           ON CONFLICT(job_type,dedupe_key) DO NOTHING""",
        (
            pid,
            content_hash,
            pid,
            rid,
            content_hash,
            content["text"],
            p["complete"],
            Jsonb({"article": content["article"]}),
            Jsonb(content),
            select,
            rid,
            Jsonb({"post": pid}),
        ),
    )
    if poll:
        polls.save(db, pid, rid, poll, content_hash=content_hash)
    for key, relation in [("replyTo", "reply_to"), ("quoteId", "quote_of")]:
        if p.get(key) and p[key] != pid:
            db.execute(
                "INSERT INTO posts(post_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (p[key],),
            )
            db.execute(
                """INSERT INTO post_relations VALUES (%s,%s,%s,%s,now()) ON CONFLICT DO NOTHING""",
                (pid, p[key], relation, rid),
            )
    save_event(db, p, rid, authors, profile_ids)


def save_event(db, p, rid, authors, profile_ids):
    """Record a timeline occurrence independently of the shared post body."""
    pid, author, date = p["id"], p["author"], p["createdAt"]
    owner = p.get("owner", author)
    observe_author(db, owner, rid, authors, profile_ids)
    repost = p["kind"] == "repost"
    event_time = p["eventAt"] if repost else (p["eventAt"] or date)
    event_id = p.get("eventId") or (None if repost else pid)
    key = f"repost:{event_id or pid + ':' + str(event_time)}" if repost else "post:" + pid
    if owner:
        db.execute(
            "DELETE FROM timeline_events WHERE displayed_post_id=%s AND owner_user_id IS NULL",
            (pid,),
        )
    elif db.execute("SELECT 1 FROM timeline_events WHERE displayed_post_id=%s", (pid,)).fetchone():
        return
    db.execute(
        """INSERT INTO timeline_events(owner_user_id,displayed_post_id,event_kind,source_event_id,dedupe_key,event_at,event_at_provenance,response_id,first_observed_at,last_observed_at)
                  VALUES (%s,%s,%s,%s,%s,%s,%s,%s,now(),now()) ON CONFLICT(owner_user_id,dedupe_key) DO UPDATE SET last_observed_at=now(),
                  event_at=coalesce(timeline_events.event_at,excluded.event_at),
                  event_at_provenance=CASE WHEN timeline_events.event_at IS NULL THEN excluded.event_at_provenance ELSE timeline_events.event_at_provenance END""",
        (
            owner["id"] if owner else None,
            pid,
            p["kind"],
            event_id,
            key,
            event_time,
            "reported" if event_time else "unknown",
            rid,
        ),
    )
    db.execute(
        "INSERT INTO marks VALUES (%s,%s,%s) ON CONFLICT DO NOTHING",
        (pid, p.get("liked", False), p.get("bookmarked", False)),
    )


def observation(db, source, endpoint, purpose):
    return _start_observation(db, source, endpoint, purpose).fetchone()["response_id"]


def _start_observation(db, source, endpoint, purpose, *, target=None):
    # An inactive or reassigned target must leave no profile receipt. The
    # binding and dependent insert share one round trip under the writer lock.
    binding, dependency, args = "", "", ()
    if target is not None:
        handle, uid = target
        binding = """matched AS (
            UPDATE targets SET user_id=%s WHERE handle=%s AND state<>'disabled'
            AND (user_id IS NULL OR user_id=%s) RETURNING handle
        ),"""
        dependency = "FROM matched"
        args = (uid, handle, uid)
    return db.execute(
        f"""WITH {binding} run AS (
               INSERT INTO fetch_runs(source_name,source_version,purpose,state,finished_at)
               SELECT %s,'1',%s,'finished',now() {dependency} RETURNING run_id
           )
           INSERT INTO raw_responses(run_id,endpoint_name,body_sanitization_version,record_scoped,last_parse_state,last_parsed_at)
           SELECT run_id,%s,'normalized-record-v1',true,'parsed',now() FROM run RETURNING response_id""",
        (*args, source, purpose, endpoint or source),
    )


def _reply_marker(item):
    # Never pass a restricted row through normalize, save_post or source_records,
    # even when a partial response includes extra fields or lacks an ID.
    if item["_unavailable"] is not True:
        return None
    try:
        pid, parent = identifier(item.get("id")), identifier(item.get("replyTo"))
    except ValueError:
        return None
    if parent == pid:
        return None
    reason = item.get("_unavailableReason")
    return {
        "id": pid,
        "replyTo": parent,
        "_unavailable": True,
        "_unavailableReason": reason if reason in ("protected", "deleted", "suspended") else "unavailable",
    }


def _save_unavailable_replies(db, markers, rid, offset):
    # Only a verified reply edge survives. Store the small, allowlisted record
    # after ordinary posts so an archive restore sees its parent first.
    db.execute(
        """WITH candidates AS (
             SELECT body,ordinal,body->>'id' AS pid,body->>'replyTo' AS parent
             FROM jsonb_array_elements(%s) WITH ORDINALITY AS m(body,ordinal)
             JOIN posts root ON root.post_id=body->>'replyTo'
             WHERE NOT root.is_stub AND root.selected_version_id IS NOT NULL
               AND root.availability='available'
               AND NOT EXISTS (SELECT FROM exclusions WHERE post_id IN (root.post_id,body->>'id'))
               AND NOT EXISTS (SELECT FROM post_relations r WHERE r.source_post_id=body->>'id'
                               AND r.relation_type='reply_to' AND r.target_post_id<>root.post_id)
           ), stubs AS (
             INSERT INTO posts(post_id,availability,availability_checked_at,availability_evidence_response_id)
             SELECT pid,'unavailable',clock_timestamp(),%s FROM candidates
             ON CONFLICT(post_id) DO UPDATE SET availability='unavailable',
                 availability_checked_at=excluded.availability_checked_at,
                 availability_evidence_response_id=excluded.availability_evidence_response_id
             WHERE posts.is_stub AND posts.selected_version_id IS NULL
               AND posts.author_user_id IS NULL AND posts.availability IN ('unknown','unavailable')
             RETURNING post_id
           ), edges AS (
             INSERT INTO post_relations
             SELECT pid,parent,'reply_to',%s,now() FROM candidates JOIN stubs ON post_id=pid
             ON CONFLICT DO NOTHING
           )
           INSERT INTO captured_items
           SELECT %s,ordinal+%s,pid,body FROM candidates JOIN stubs ON post_id=pid""",
        (Jsonb(list(markers.values())), rid, rid, rid, offset),
    )


def _fill_reference(db, post, rid, authors, profile_ids, profiles):
    """An existing ID can predate the first verified author or publication date."""
    author = post["author"]
    known = profiles.get(author["id"])
    if not known:
        return
    if post["createdAt"]:
        db.execute(
            """UPDATE posts SET source_created_at=%s, source_created_at_provenance='reported'
               WHERE post_id=%s AND source_created_at IS NULL AND author_user_id=%s""",
            (post["createdAt"], post["id"], author["id"]),
        )
    # Keep a known profile. Only fill fields that were missing in the archive.
    missing = {
        key: author[key] if not known[key] else None for key in ("handle", "name", "avatar")
    }
    if any(missing.values()):
        observe_author(db, clean_author({"id": author["id"], **missing}), rid, authors, profile_ids)
        known.update({k: v for k, v in missing.items() if v})


def _selected_versions(db, ids):
    return db.execute(
        """SELECT p.post_id,p.author_user_id,v.raw_post,v.rich_text->'poll' AS poll FROM posts p
           JOIN post_versions v ON v.version_id=p.selected_version_id
           WHERE p.post_id=ANY(%s)""",
        (ids,),
    )


def ingest_page(
    db,
    page,
    source="import",
    *,
    endpoint=None,
    profile_ids=None,
    preserve_snapshots=False,
    restore_profiles_separately=False,
):
    if (
        not isinstance(page, dict)
        or not isinstance(page.get("posts"), list)
        or len(page["posts"]) > 5000
    ):
        raise ValueError("Expected an object with up to 5000 posts")
    ids, items, markers = [], [], {}
    for item in page["posts"]:
        if not isinstance(item, dict):
            raise ValueError("Expected a post object")
        if "_unavailable" in item:
            marker = _reply_marker(item)
            if marker:
                markers[marker["id"]] = marker
            continue
        ids.append(identifier(item.get("id")))
        items.append(item)
    # The page writer is already in a pipeline on remote collectors.
    # Queue the three independent reads before consuming any result. Later
    # batches must see previous writes when an ID occurs across a boundary.
    batch_size = 64
    guard(db)
    receipt = _start_observation(db, source, endpoint, "import")
    removed = db.execute("SELECT post_id FROM exclusions WHERE post_id=ANY(%s)", (ids,))
    first = _selected_versions(db, ids[:batch_size]) if ids else None
    rid = receipt.fetchone()["response_id"]
    excluded = {row["post_id"] for row in removed}
    saved = 0
    authors = None if restore_profiles_separately else {}
    # Keep the caller's pipeline open through the last batch so it can
    # flush writes with the fenced progress update. Earlier batches still
    # sync before loading the next set of versions. A failed statement
    # rolls back the entire transaction including its checkpoint.
    for start in range(0, len(ids), batch_size):
        batch = ids[start : start + batch_size]
        current = (first if not start else _selected_versions(db, batch)).fetchall()
        selected = {row["post_id"]: dict(row["raw_post"], poll=row["poll"]) for row in current}
        by_author = {row["post_id"]: row["author_user_id"] for row in current}
        existing = {
            by_author[pid] for index, pid in enumerate(batch, start)
            if pid in by_author and items[index].get("kind") == "repost"
            and profile_ids and by_author[pid] in profile_ids
        }
        profiles = {
            row["id"]: row for row in db.execute(
                """SELECT a.id,a.name,a.handle,EXISTS(
                       SELECT FROM profile_assets WHERE user_id=a.id AND role='avatar') AS avatar
                   FROM current_authors a WHERE id=ANY(%s)""",
                (list(existing),),
            )
        } if existing else {}
        flush_batch = Pipeline.is_supported() and (
            start + batch_size < len(ids) or not db.pgconn.pipeline_status
        )
        with db.pipeline() if flush_batch else nullcontext():
            for ordinal, pid in enumerate(batch, start):
                if pid in excluded:
                    continue
                item = items[ordinal]
                p = normalize(item)
                if preserve_snapshots and "poll" not in p:
                    # Earlier bundles kept the provider poll only in their evidence.
                    evidence = item.get("_evidence")
                    if (isinstance(evidence, dict) and evidence.get("id") == pid and p["author"]
                            and isinstance(evidence.get("author"), dict)
                            and evidence["author"].get("id") == p["author"]["id"]):
                        if poll := polls.normalize(evidence.get("poll"), evidence.get("card")):
                            p["poll"] = poll
                # Keep attribution for replies, quotes and reposts without scheduling
                # their authors' profile images. Existing snapshots remain untouched.
                for role in ("author", "owner"):
                    author = p.get(role)
                    if not author:
                        continue
                    attribution = item.get("_context") or (
                        profile_ids is not None and author["id"] not in profile_ids
                    )
                    if attribution:
                        author.update(bio=None, avatar=None, banner=None)
                    if source in ("fxembed", "muse-xkit-fxembed") and not preserve_snapshots:
                        evidence = item.get("_evidence")
                        if isinstance(evidence, dict):
                            raw = (evidence.get("author") if role == "author"
                                   else item.get("_ownerProfile") or evidence.get("reposted_by"))
                            profile = snapshot_profile(raw, author["id"], attribution_only=attribution)
                            if profile:
                                author["_profile"] = profile
                                author["_private"] = endpoint == "fxembed-session" or raw.get("protected") is True
                if item.get("_context"):
                    p["_context"] = True
                if (p.get("replyTo") and source == "fxembed" and
                        item.get("_parentNotice") in ("deleted", "protected", "suspended", "unavailable")):
                    p["_parentNotice"] = item["_parentNotice"]
                # A repost is evidence of the event, not a second observation
                # of a complete original. Keep a replayable reference only.
                reference = (
                    p["kind"] == "repost"
                    and p.get("eventId") != pid
                    and not (
                        preserve_snapshots
                        and (p["text"] or p["media"] or p["article"] or p["complete"])
                    )
                    and selected.get(pid, {}).get("complete")
                    and p["author"] is not None
                    and p["author"]["id"] == by_author.get(pid)
                )
                if preserve_snapshots and item.get("_pollUpdate"):
                    if not (pid in selected and p.get("poll") and p["author"]
                            and p["author"]["id"] == by_author.get(pid)):
                        raise ValueError("Missing original poll post")
                    poll = polls.merge(selected[pid].get("poll"), p["poll"])
                    polls.save(db, pid, rid, poll)
                    selected[pid]["poll"] = poll
                    p["_pollUpdate"] = True
                elif reference:
                    _fill_reference(db, p, rid, authors, profile_ids, profiles)
                    save_event(db, p, rid, authors, profile_ids)
                    if p.get("poll"):
                        poll = polls.merge(selected[pid].get("poll"), p["poll"])
                        polls.save(db, pid, rid, poll)
                        selected[pid]["poll"] = poll
                    p = {
                        key: p[key]
                        for key in ("id", "kind", "owner", "eventId", "eventAt", "poll")
                        if key in p
                    }
                    p.update(author={"id": by_author[pid]}, complete=False)
                else:
                    save_post(db, p, rid, authors, selected, profile_ids)
                    if p["author"]:
                        by_author.setdefault(pid, p["author"]["id"])
                # Save the profile once per user/response, not on every captured post.
                for role in ("author", "owner"):
                    if p.get(role) and "_profile" in p[role]:
                        p[role] = {k: v for k, v in p[role].items() if not k.startswith("_")}
                db.execute(
                    "INSERT INTO captured_items VALUES (%s,%s,%s,%s)",
                    (rid, ordinal, pid, Jsonb(p)),
                )
                if (
                    not reference
                    and source in EVIDENCE_SOURCES
                    and isinstance(item.get("_evidence"), dict)
                ):
                    raw = item["_evidence"]
                    db.execute(
                        "INSERT INTO source_records VALUES (%s,%s,%s,%s,%s,%s)",
                        (rid, ordinal, pid, source, Jsonb(raw), digest(raw)),
                    )
                if p.get("poll") and source == "fxembed" and endpoint != "fxembed-session":
                    polls.schedule(db, pid)
                saved += 1
    if markers:
        _save_unavailable_replies(db, markers, rid, len(ids))
    return {"saved": saved, "excluded": len(ids) - saved}


def exclude(db, pid):
    exclude_many(db, [pid])


def exclude_many(db, ids):
    guard(db)
    ids = [identifier(pid) for pid in ids]
    if not ids:
        return
    db.execute(
        "INSERT INTO exclusions(post_id) SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING", (ids,)
    )
    db.execute(
        """UPDATE source_progress SET
           reply_ids=ARRAY(SELECT id FROM unnest(reply_ids) id WHERE id<>ALL(%s)),
           direct_reply_ids=CASE WHEN direct_reply_ids IS NOT NULL THEN
               ARRAY(SELECT id FROM unnest(direct_reply_ids) id WHERE id<>ALL(%s)) END,
           reply_state=CASE WHEN reply_state='visible_only' OR
               (provider='fxembed' AND mode='status' AND state='endpoint_exhausted' AND cursor IS NULL)
               THEN 'visible_only' ELSE 'partial' END WHERE reply_ids && %s::text[]""",
        (ids, ids, ids),
    )
    db.execute("DELETE FROM reply_expansions WHERE post_id=ANY(%s)", (ids,))
    db.execute("DELETE FROM parse_failures WHERE post_id=ANY(%s)", (ids,))
    db.execute("DELETE FROM jobs WHERE job_type='poll_refresh' AND dedupe_key=ANY(%s)", (ids,))
    db.execute("DELETE FROM private_fx_items WHERE post_id=ANY(%s)", (ids,))
    db.execute("DELETE FROM captured_items WHERE post_id=ANY(%s)", (ids,))
    db.execute("DELETE FROM marks WHERE post_id=ANY(%s)", (ids,))
    db.execute("DELETE FROM timeline_events WHERE displayed_post_id=ANY(%s)", (ids,))
    db.execute("DELETE FROM post_relations WHERE source_post_id=ANY(%s)", (ids,))
    db.execute(
        """UPDATE posts SET selected_version_id=NULL,author_user_id=NULL,source_created_at=NULL,
           source_created_at_provenance='unknown',is_stub=true WHERE post_id=ANY(%s)""",
        (ids,),
    )
    versions = "SELECT version_id FROM post_versions WHERE post_id=ANY(%s)"
    slots = f"SELECT slot_id FROM media_slots WHERE post_version_id IN ({versions})"
    db.execute(
        f"DELETE FROM jobs WHERE media_variant_id IN (SELECT variant_id FROM media_variants WHERE slot_id IN ({slots}))",
        (ids,),
    )
    hashes = db.execute(
        f"DELETE FROM media_variants WHERE slot_id IN ({slots}) RETURNING object_sha256", (ids,)
    ).fetchall()
    db.execute(f"DELETE FROM media_slots WHERE post_version_id IN ({versions})", (ids,))
    db.execute("DELETE FROM post_versions WHERE post_id=ANY(%s)", (ids,))
    retire_unused(db, {r["object_sha256"] for r in hashes if r["object_sha256"]})


def retire_unused(db, hashes):
    # A pending generation may belong to another post uploading identical
    # bytes. Only finish_upload or recovery can decide its fate.
    if not hashes:
        return
    db.execute(
        """WITH retired AS (
            UPDATE object_replicas r SET retired=true
            WHERE r.object_sha256=ANY(%s) AND NOT retired AND state<>'pending'
              AND NOT EXISTS (SELECT 1 FROM object_references v WHERE v.sha256=r.object_sha256)
            RETURNING replica_id
        ) INSERT INTO jobs(job_type,dedupe_key,payload,priority)
        SELECT 'gc',replica_id::text,jsonb_build_object('replica',replica_id),15 FROM retired
        ON CONFLICT(job_type,dedupe_key) DO NOTHING""",
        (sorted(hashes),),
    )

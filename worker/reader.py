import base64
import json
import re
from datetime import date, datetime

from .fx_profile import VISIBLE_BIO, enrich_account
from .ingest import identifier, timestamp
from .media_progress import MEDIA_STATUS

POST_JOIN = " JOIN posts p ON p.post_id=e.displayed_post_id"
VERSION_JOIN = " JOIN post_versions v ON v.version_id=p.selected_version_id"
AUTHOR_JOIN = " LEFT JOIN current_authors a ON a.id=p.author_user_id"
OWNER_JOIN = " LEFT JOIN current_authors o ON o.id=e.owner_user_id"
MARK_JOIN = " LEFT JOIN marks m ON m.post_id=p.post_id"
POST_JOINS = POST_JOIN + VERSION_JOIN + AUTHOR_JOIN + OWNER_JOIN + MARK_JOIN
POST_FROM = " FROM timeline_events e" + POST_JOINS

LOCAL_ATTACHMENTS = f""" v.rich_text->'poll' AS poll, coalesce((SELECT jsonb_agg({MEDIA_STATUS} ||
    CASE WHEN s.role='card_image' THEN jsonb_build_object('pollIndex',s.slot_index) ELSE '{{}}'::jsonb END ||
    jsonb_build_object('kind',CASE WHEN s.media_kind='animated_gif' THEN 'video' ELSE s.media_kind END,
    'alt',s.alt_text) ORDER BY s.slot_index) FROM media_slots s JOIN media_variants mv USING(slot_id)
    WHERE s.post_version_id=v.version_id AND mv.state<>'not_selected'),'[]') media
"""

# Older personal timeline snapshots stored the repost as its own post. A
# wrapper, its original and unrelated posts may all start with the same text.
# Check the event and this version's capture before decoding any attribution.
_ATTRIBUTION = re.compile(r"转自 @([A-Za-z0-9_]{1,15})(?:\r?\n|\Z)")


def _wrapper_column(*, event=False):
    # The cleanup reader uses a synthetic event without source_event_id.
    # Check only candidate rows, using the owner/source and capture indexes.
    candidate = (
        "e.event_kind='repost' AND o.id=p.author_user_id"
        if event
        else "v.version_id IS NOT NULL"
    )
    same_event = "AND w.event_id::text=e.event_id::text" if event else ""
    return f"""CASE WHEN {candidate} THEN EXISTS (
        SELECT FROM timeline_events w
        WHERE w.owner_user_id=p.author_user_id AND w.source_event_id=p.post_id
          AND w.event_kind='repost' AND w.displayed_post_id=p.post_id {same_event}
          AND EXISTS (
              SELECT FROM captured_items c JOIN raw_responses r USING(response_id)
              WHERE c.response_id=v.response_id AND c.post_id=p.post_id
                AND c.body->>'kind'='repost' AND c.body->>'eventId'=p.post_id
                AND c.body->'owner'->>'id'=p.author_user_id
                AND c.body->'author'->>'id'=p.author_user_id
                AND (EXISTS (SELECT FROM private_fx_items i WHERE i.post_id=p.post_id)
                     OR r.endpoint_name='fxembed-session'
                     OR (r.endpoint_name IN ('restore','import')
                         AND (starts_with(v.full_text,'转自 @')
                              OR v.full_text='原帖不可用，仅保留转推记录。')))
          )
    ) END AS "_legacyRepost","""


POST_COLUMNS = (
    """SELECT p.post_id id,p.source_created_at AS "createdAt",v.full_text AS text,v.rich_text->>'article' article,
  (SELECT reason FROM displayed_post_issues rp WHERE rp.post_id=p.post_id) AS "remoteState",
  (SELECT observed_at FROM displayed_post_issues rp WHERE rp.post_id=p.post_id) AS "remoteObservedAt",
  jsonb_build_object('id',a.id,'handle',a.handle,'name',coalesce(a.name,a.handle,a.id,'作者未知'),'bio',a.bio,'avatar',profile_media(a.id,'avatar'),
    'profile',a.profile,'protected',EXISTS(SELECT FROM protected_authors pa WHERE pa.user_id=a.id)) author,
  jsonb_build_object('id',o.id,'handle',o.handle,'name',coalesce(o.name,o.handle,o.id),
    'profile',o.profile,'protected',EXISTS(SELECT FROM protected_authors pa WHERE pa.user_id=o.id)) owner,
  e.first_observed_at AS "archivedAt",e.event_kind kind,e.event_at AS "eventAt",e.event_id::text AS "eventId",
  (SELECT jsonb_build_object(
      'views',sr.body->'views','likes',sr.body->'likes',
      'reposts',coalesce(sr.body->'reposts',sr.body->'retweets'),
      'replies',sr.body->'replies','bookmarks',sr.body->'bookmarks')
    FROM (SELECT body FROM source_records WHERE post_id=p.post_id
          ORDER BY response_id DESC,ordinal LIMIT 1) sr) metrics,
  coalesce(m.liked,false) liked,coalesce(m.bookmarked,false) bookmarked,
"""
    + _wrapper_column(event=True)
    + LOCAL_ATTACHMENTS
)

def _links(post):
    return f""",(SELECT target_post_id FROM post_relations
                  WHERE source_post_id={post} AND relation_type='quote_of' LIMIT 1) AS "quoteId",
                (SELECT target_post_id FROM post_relations
                  WHERE source_post_id={post} AND relation_type='reply_to' LIMIT 1) AS "replyTo" """


POST_FIELDS = POST_COLUMNS + _links("p.post_id")
POST_SELECT = POST_FIELDS + POST_FROM
ORDER = " ORDER BY e.event_at DESC NULLS LAST,e.event_id DESC"
# Match scripts/feed-index.sql. A single tuple bound lets PostgreSQL descend
# directly to the page even when the tail includes events of unknown date.
FEED_TIME = "coalesce(e.event_at, '-infinity'::timestamptz)"

# A relation may outlive its target. Do not reconstruct previews from source
# records, stubs, or a post whose access has since been restricted.
VISIBLE_LINK = """p.availability='available' AND NOT p.is_stub AND p.selected_version_id IS NOT NULL
    AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
    AND (NOT EXISTS (SELECT FROM source_records sr WHERE sr.post_id=p.post_id
                    AND sr.body #>> '{author,protected}'='true')
         OR EXISTS (SELECT FROM private_fx_items item WHERE item.post_id=p.post_id))"""

RELATED_POSTS = (
    POST_SELECT
    + " WHERE p.post_id=ANY(%s) AND "
    + VISIBLE_LINK
    + """ AND e.event_id=(
        SELECT e2.event_id FROM timeline_events e2 WHERE e2.displayed_post_id=p.post_id
        ORDER BY (e2.event_kind='repost'),e2.event_id LIMIT 1)"""
)


def polls(db, ids):
    # Project only the current version. Reuse the detail serializer so each
    # choice gets only the local media visible to this viewer.
    rows = db.execute(
        f"""SELECT p.post_id id, {LOCAL_ATTACHMENTS}
            FROM posts p {VERSION_JOIN}
            WHERE p.post_id=ANY(%s) AND jsonb_typeof(v.rich_text->'poll'->'choices')='array'
            AND {VISIBLE_LINK}""",
        (ids,),
    )
    return {row["id"]: iso(row)["poll"] for row in rows}


def media_status(db, ids):
    # A reader may be viewing a previous version. Apply the same visibility
    # rules as linked previews and never expose profile assets or source URLs.
    return [
        row["media"]
        for row in db.execute(
            f"""SELECT {MEDIA_STATUS} AS media
                FROM media_variants mv JOIN media_slots s USING(slot_id)
                JOIN post_versions v ON v.version_id=s.post_version_id
                JOIN posts p ON p.post_id=v.post_id
                WHERE mv.variant_id=ANY(%s::bigint[]) AND mv.state<>'not_selected'
                AND {VISIBLE_LINK} ORDER BY mv.variant_id""",
            (ids,),
        )
    ]


def iso(row):
    poll = row.get("poll")
    if poll:
        # The raw CDN URLs are archival inputs. Only return local, verified
        # links (or a pending slot ID for the normal media status endpoint).
        choices = poll["choices"]
        for choice in choices:
            choice.pop("imageUrl", None)
        attachments = []
        for item in row["media"]:
            index = item.pop("pollIndex", None)
            if index is None:
                attachments.append(item)
            elif 0 <= index < len(choices):
                choices[index].update(image=item["url"], imageMedia=item)
        row["media"] = attachments
    elif "poll" in row:
        row.pop("poll")
    if row.pop("_legacyRepost", False):
        match = _ATTRIBUTION.match(row.get("text") or "")
        if match:
            row["text"] = row["text"][match.end() :]
        # A handle may have changed owners. Never resolve it to a local user.
        row["repostAuthor"] = {
            "id": None,
            "handle": match[1] if match else None,
            "name": None,
            "avatar": None,
        }
    if "metrics" in row:
        row["metrics"] = {
            k: v
            for k, v in (row["metrics"] or {}).items()
            if type(v) is int and 0 <= v <= 9007199254740991
        }

    for name in (
        "remoteObservedAt",
        "archivedAt",
        "eventAt",
        "createdAt",
        "observedAt",
        "updatedAt",
        "lastSuccess",
    ):
        if isinstance(row.get(name), (datetime, date)):
            row[name] = row[name].isoformat()
    return row


def _previews(quotes="%s", linked="%s"):
    # A reply needs its parent identity only. Do not join parent text,
    # hydrate its media, or expand any preview recursively.
    return (
        """SELECT p.post_id id,p.source_created_at AS "createdAt",
            left(v.full_text,2048) AS text,left(v.rich_text->>'article',2048) AS article,
            jsonb_build_object('id',a.id,'handle',a.handle,'name',coalesce(a.name,a.handle,a.id,'作者未知'),
                               'avatar',profile_media(a.id,'avatar'),'profile',a.profile,
                               'protected',EXISTS(SELECT FROM protected_authors pa WHERE pa.user_id=a.id)) author,"""
        + _wrapper_column()
        + LOCAL_ATTACHMENTS
        + f""" FROM posts p LEFT JOIN current_authors a ON a.id=p.author_user_id
            LEFT JOIN post_versions v ON v.version_id=p.selected_version_id AND p.post_id=ANY({quotes})
            WHERE p.post_id=ANY({linked}) AND """
        + VISIBLE_LINK
    )


def _attach_context(db, rows, previews=None):
    if previews is None:
        quotes = {row["quoteId"] for row in rows if row["quoteId"]}
        linked = quotes | {row["replyTo"] for row in rows if row["replyTo"]}
        previews = db.execute(_previews(), (list(quotes), list(linked))) if linked else ()
    lookup = {}
    for item in previews:
        if isinstance(item["createdAt"], str):
            item["createdAt"] = datetime.fromisoformat(item["createdAt"])
        lookup[item["id"]] = iso(item)
    for row in rows:
        row["quote"] = lookup.get(row["quoteId"])
        parent = lookup.get(row["replyTo"])
        row["parentAuthor"] = parent["author"] if parent else None


def _feed_previews(links):
    return _previews(
        f'ARRAY(SELECT "quoteId" FROM {links} WHERE "quoteId" IS NOT NULL)',
        f'ARRAY(SELECT "quoteId" FROM {links} WHERE "quoteId" IS NOT NULL UNION ALL '
        f'SELECT "replyTo" FROM {links} WHERE "replyTo" IS NOT NULL)',
    )


# An absent parent may just be outside this viewer's archive. Only show
# explicit evidence for an exact relation; readable local snapshots win.
_PARENT_NOTICES = """
SELECT DISTINCT ON (p.post_id) p.post_id id,CASE
    WHEN p.availability='deleted_confirmed' OR rp.reason='deleted' THEN 'deleted'
    WHEN EXISTS(SELECT FROM remote_accounts a WHERE a.user_id=p.author_user_id
        AND a.reason='suspended' AND a.resolved_at IS NULL) THEN 'suspended'
    WHEN p.availability='restricted' OR rp.reason='restricted' THEN 'protected'
    WHEN p.is_stub AND p.availability='unavailable' THEN coalesce((
        SELECT c.body->>'_unavailableReason' FROM captured_items c
        WHERE c.post_id=p.post_id AND c.response_id=p.availability_evidence_response_id
          AND c.body->'_unavailable'='true'::jsonb LIMIT 1), 'unavailable')
    WHEN p.availability='unavailable' OR rp.reason='unavailable' THEN 'unavailable'
    WHEN p.is_stub THEN evidence.reason
    END AS unavailable
FROM parent_keys k JOIN posts p ON p.post_id=k.id
LEFT JOIN remote_posts rp ON rp.post_id=p.post_id AND rp.resolved_at IS NULL
LEFT JOIN LATERAL (
    SELECT c.body->>'_parentNotice' AS reason,c.response_id
    FROM captured_items c WHERE p.is_stub AND c.post_id=k.child
        AND c.body->>'replyTo'=p.post_id AND c.body ? '_parentNotice'
    ORDER BY c.response_id DESC LIMIT 1
) evidence ON true
WHERE NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
ORDER BY p.post_id,evidence.response_id DESC NULLS LAST
"""

_PROFILE_PARENTS = """
, parent_keys AS MATERIALIZED (
    SELECT "replyTo" id,displayed_post_id child FROM feed_keys
    WHERE "replyTo" IS NOT NULL AND "replyTo"<>displayed_post_id
), parent_posts AS MATERIALIZED (
""" + RELATED_POSTS.replace("%s", "ARRAY(SELECT id FROM parent_keys)") + """
), context_links AS (
    SELECT "quoteId","replyTo" FROM feed_keys UNION ALL SELECT "quoteId","replyTo" FROM parent_posts
) """
_PARENT_FIELDS = """, CASE WHEN e.pos=1 THEN (
    SELECT json_agg(row_data) FROM (
        SELECT row_to_json(p) row_data FROM parent_posts p
        UNION ALL SELECT row_to_json(n) FROM (""" + _PARENT_NOTICES + """) n
        WHERE n.unavailable IN ('deleted','protected','suspended','unavailable')
           AND NOT EXISTS(SELECT FROM parent_posts a WHERE a.id=n.id)
    ) pairs
) END AS _parents"""


def _identity(alias, value, *, historical=False):
    # Only interpolate internal SQL aliases. UID links are canonical; an
    # explicit @ still searches a numeric handle. A handle can be recycled:
    # use the history index for candidates, then recheck the current name on
    # the scoped author. Never expand one UID to a namesake's timeline.
    if re.fullmatch(r"[0-9]+", value):
        return f"{alias}.id=%s", [value]
    handle = value.lstrip("@")
    current = """SELECT h.user_id FROM handle_history h JOIN current_authors c ON c.id=h.user_id
        WHERE h.normalized_handle=lower(%s) AND lower(c.handle)=lower(%s)
        ORDER BY h.last_observed_at DESC,h.history_id DESC LIMIT 1"""
    if historical:
        # Direct profile links can refer to old names. An active holder
        # takes precedence; an old UID must still pass current_authors.
        return f"""{alias}.id=coalesce(({current}),(
            SELECT user_id FROM handle_history WHERE normalized_handle=lower(%s)
            ORDER BY last_observed_at DESC,history_id DESC LIMIT 1))""", [handle, handle, handle]
    return f"{alias}.id=({current})", [handle, handle]


def _read_cursor(cursor, sort, pin_feed):
    # Legacy cursors carry just the last event. A profile can also carry
    # the already displayed pin (or None for no pin). That fourth field
    # may only EXCLUDE a row, never grant or promote one.
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor))
        if not isinstance(values, list) or len(values) not in (3, 4):
            raise ValueError
        point, uid, order, *pinned = values
        if order != sort or (pinned and not pin_feed):
            raise ValueError
        if pinned and pinned[0] is not None:
            identifier(pinned[0])
        if uid is None and point is None and pinned and pinned[0]:
            return None, None, pinned  # First page contained just the pin.
        return point, int(identifier(uid)), pinned
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid feed cursor") from exc


# Shared by the directory and home. Automatic comment checks and enrichment
# never establish an independent request for the surrounding conversation.
_REQUESTED_STATUS = """j.job_type='status' AND j.parent_job_id IS NULL
      AND NOT j.payload ?| ARRAY['mark','replyQueue'] AND NOT starts_with(j.dedupe_key,'enrich:')"""


def _home_scope(*, seek):
    # Keep short index seeks from building a hash of the entire capture history
    # just to check a handful of posts. Allow set-based plans for full scans.
    probe = " OFFSET 0" if seek else ""
    return f"""(
        e.owner_user_id IN (
            SELECT user_id FROM targets WHERE user_id IS NOT NULL
            UNION ALL SELECT x_uid FROM xarchive.site_links WHERE kind='handle' AND x_uid IS NOT NULL
        )
        OR (e.event_kind<>'repost' AND (
            e.displayed_post_id IN (SELECT target FROM xarchive.site_links WHERE kind='status')
            OR EXISTS (SELECT FROM xarchive.jobs j WHERE {_REQUESTED_STATUS}
                       AND j.payload->>'id'=e.displayed_post_id{probe})))
        OR EXISTS (
            SELECT FROM xarchive.captured_items c JOIN xarchive.raw_responses r USING(response_id)
            WHERE c.post_id=e.displayed_post_id
              AND coalesce(c.body->'owner'->>'id',c.body->'author'->>'id')=e.owner_user_id
              AND (r.endpoint_name IN ('import','restore','gallery-dl','muse-xkit-rsshub','twitterapi')
                   OR (r.endpoint_name='muse-xkit-fxembed' AND c.ordinal=0))
              AND NOT c.body ? '_context' AND c.body->>'kind'=e.event_kind
              AND NOT EXISTS (
                  SELECT FROM xarchive.post_relations q JOIN xarchive.captured_items src ON src.post_id=q.source_post_id
                  WHERE q.target_post_id=c.post_id AND q.relation_type='quote_of'
                    AND src.response_id=c.response_id AND src.body->>'quoteId'=c.post_id
              ){probe}
        )
    )"""


def feed(db, args, *, viewer=None, linked_only=False):
    limit = args.get("limit", "40")
    if not isinstance(limit, str) or not re.fullmatch(r"(?:[1-9]|[1-3][0-9]|40)", limit):
        raise ValueError("Feed limit must be between 1 and 40")
    limit = int(limit)
    owner = args.get("owner")
    kind = args.get("kind")
    # Members already read site_reader.event_candidates, restricted to their
    # linked owners and individual status grants. Never rescan global sources.
    home = (not linked_only and args.get("home") == "1" and not owner
            and args.get("collection") not in ("liked", "bookmarked"))
    # On the archive's base tables, every displayed ID references a post.
    # Probe only the sparse exceptions rather than fetching a heap row for
    # every entry just to sort a pin or count posts. Scoped reads keep both
    # permission-checked relations, including on cursor continuations.
    keys_only = (
        not linked_only and (home or owner) and kind not in ("media", "article")
        and not any(args.get(k) for k in ("q", "author", "remote", "following"))
        and args.get("collection") not in ("liked", "bookmarked")
    )
    selection = " FROM timeline_events e"
    if keys_only:
        visible = """NOT EXISTS (SELECT FROM posts missing WHERE missing.post_id=e.displayed_post_id
                                AND missing.selected_version_id IS NULL OFFSET 0)"""
    else:
        selection += POST_JOIN
        visible = "p.selected_version_id IS NOT NULL"
    clauses = []
    params = []

    def clause(sql, *values):
        clauses.append(sql)
        params.extend(values)

    if query := args.get("q"):
        selection += VERSION_JOIN
        text = "strpos(lower(concat_ws(' ',v.full_text,v.rich_text->>'article',a.name,a.handle)),lower(%s))>0"
        if viewer is None:
            clause(text, query[:1000])
        else:
            clause(
                "(" + text + """ OR a.id IN (SELECT user_id FROM xarchive.site_author_aliases
                WHERE owner_id=%s AND strpos(lower(alias),lower(%s))>0))""",
                query[:1000], viewer, query[:1000],
            )
    if query or args.get("author"):
        selection += AUTHOR_JOIN
    if author := args.get("author"):
        match, values = _identity("a", author)
        clause(match, *values)
    if args.get("owner") or args.get("following") == "1":
        selection += OWNER_JOIN
    if owner:
        match, values = _identity("o", owner)
        clause(match, *values)
    if args.get("remote") == "unavailable":
        clause("EXISTS(SELECT FROM displayed_post_issues rp WHERE rp.post_id=p.post_id)")
    if args.get("following") == "1":
        clause("""EXISTS(SELECT 1 FROM targets t WHERE t.state<>'disabled' AND
          (t.user_id=e.owner_user_id OR (t.user_id IS NULL AND lower(t.handle)=lower(o.handle))))""")
    # Resolve the pin, visible page keys and filtered count in one snapshot.
    # No extra round trip per page, even when the author has no pin.
    prefix = ""
    pin = "(e.displayed_post_id=(SELECT post_id FROM pinned))"
    pin_feed = (owner and kind == "original" and args.get("sort", "latest") == "latest"
                and not any(args.get(k) for k in ("q", "since", "until", "remote", "collection", "author", "following")))
    cursor = args.get("cursor")
    sort = args.get("sort", "latest")
    pin_seen = []
    if cursor:
        point, uid, pin_seen = _read_cursor(cursor, sort, pin_feed)
    if pin_feed and (not pin_seen or args.get("includeTotal") != "0"):
        match, pin_params = _identity("a", owner)
        prefix = f"""WITH pinned AS (
            SELECT pp.post_id,pp.user_id FROM profile_pins pp JOIN current_authors a ON a.id=pp.user_id
            JOIN posts p ON p.post_id=pp.post_id AND p.author_user_id=pp.user_id
            WHERE {match} AND NOT p.is_stub AND p.selected_version_id IS NOT NULL
              AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
            ORDER BY pp.observed_at DESC LIMIT 1
        ) """
        params[:0] = pin_params
        clause(f"(e.event_kind='original' OR (e.event_kind='reply' AND {pin}))")
    elif kind in ("original", "reply", "repost"):
        clause("e.event_kind=%s", kind)
    elif kind == "media":
        clause(
            "EXISTS(SELECT 1 FROM media_slots s JOIN media_variants mv USING(slot_id) WHERE post_version_id=p.selected_version_id AND s.role<>'card_image' AND mv.state<>'not_selected')"
        )
    elif kind == "article":
        if not query:
            selection += VERSION_JOIN
        clause("v.rich_text->>'article' IS NOT NULL")
    if args.get("collection") in ("liked", "bookmarked"):
        selection += MARK_JOIN
        clause("m." + args["collection"])
    for key, op in (("since", ">="), ("until", "<")):
        if value := args.get(key):
            day = date.fromisoformat(value)
            clause(
                "e.event_at "
                + op
                + " %s::date"
                + (" + interval '1 day'" if key == "until" else ""),
                day,
            )
    if sort not in ("oldest", "latest", "archived"):
        raise ValueError("Unknown feed order")
    ascending = sort == "oldest"
    op = ">" if ascending else "<"
    order = (" ORDER BY e.event_at ASC NULLS LAST,e.event_id ASC" if ascending
             else f" ORDER BY {FEED_TIME} DESC,e.event_id DESC")
    if sort == "archived":
        order = " ORDER BY e.first_observed_at DESC,e.event_id DESC"
    promote = bool(prefix and not cursor)
    if promote:
        order = f" ORDER BY {pin} DESC NULLS LAST," + order.removeprefix(" ORDER BY ")

    def filtered(*, count=False):
        predicates = list(clauses)
        if home:
            predicates.append(_home_scope(seek=not count and not ascending and kind != "article"))
        return selection + " WHERE " + " AND ".join([visible, *predicates])

    def count_events():
        if home and keys_only:
            # displayed_post_id is a non-null FK. For a full archive count we
            # only need to subtract posts with no selected version. Keep both
            # sides narrow, avoiding a random heap lookup per timeline event.
            where = " AND ".join([*clauses, _home_scope(seek=False)])
            sql = f"""SELECT count(*) AS n FROM (
                SELECT e.displayed_post_id FROM timeline_events e WHERE {where} OFFSET 0
            ) visible WHERE NOT EXISTS (
                SELECT FROM (SELECT post_id FROM posts WHERE selected_version_id IS NULL OFFSET 0) missing
                WHERE missing.post_id=visible.displayed_post_id
            )"""
        else:
            sql = prefix + "SELECT count(*) AS n " + filtered(count=True)
        return db.execute(sql, params).fetchone()["n"]

    if not cursor and "checkHead" in args and args.get("countOnly") != "1":
        # Reapply the same visibility, filters and pin before comparing. Never
        # count or hydrate a timeline simply to check for new events.
        head_sql = "SELECT e.event_id " + filtered()
        head_params = [*params, limit]
        if promote:
            # A very old pin can only displace the last item of the latest
            # page. Read that page by index, add the authorized pin once and
            # sort the small union. Never sort the entire profile on focus.
            head_sql = f"""SELECT e.event_id FROM (
                (SELECT e.event_id,e.event_at,e.displayed_post_id {filtered()}
                 ORDER BY {FEED_TIME} DESC,e.event_id DESC LIMIT %s)
                UNION
                SELECT e.event_id,e.event_at,e.displayed_post_id
                FROM pinned pp JOIN timeline_events e ON e.displayed_post_id=pp.post_id
                    AND e.owner_user_id=pp.user_id
                WHERE e.event_kind IN ('original','reply')
            ) e """
            head_params.append(limit)
        head = db.execute(prefix + head_sql + order + " LIMIT %s", head_params).fetchall()
        if args["checkHead"] == ",".join(str(row["event_id"]) for row in head):
            return {"unchanged": True}
    total = None
    # Keep the global feed's index seek. Only bounded owner selections need
    # the window, and never run it again for ordinary cursor continuations.
    count_only = not cursor and args.get("countOnly") == "1"
    needs_count = count_only or args.get("includeTotal") != "0"
    counted = bool(owner and not cursor and needs_count and not count_only)
    if count_only:
        return {"total": count_events()}
    if cursor and needs_count:
        total = count_events()
    if cursor and pin_seen:
        # Keep the original seek order even if a different post was pinned
        # after page one. A pinned reply appeared only on that first page.
        if prefix:
            clause("e.event_kind='original'")
        if pin_seen[0]:
            clause("e.displayed_post_id<>%s", pin_seen[0])
    elif cursor and prefix:
        clause("e.displayed_post_id IS DISTINCT FROM (SELECT post_id FROM pinned)")
    if cursor and uid is not None:
        try:
            if sort == "archived":
                clause(
                    "(e.first_observed_at,e.event_id)<(%s::timestamptz,%s)",
                    timestamp(point),
                    int(uid),
                )
            elif sort == "latest":
                clause(
                    f"({FEED_TIME},e.event_id)<(coalesce(%s::timestamptz,'-infinity'::timestamptz),%s)",
                    timestamp(point) if point is not None else None,
                    int(uid),
                )
            elif point is None:
                clause("e.event_at IS NULL AND e.event_id" + op + "%s", int(uid))
            else:
                clause(
                    "((e.event_at,e.event_id)"
                    + op
                    + "(%s::timestamptz,%s) OR e.event_at IS NULL)",
                    timestamp(point),
                    int(uid),
                )
        except Exception as exc:
            raise ValueError("Invalid feed cursor") from exc
    # Sort narrow event keys before hydrating the page. Repeat the order
    # outside the limit since joins do not preserve subquery order.
    page = (
        "SELECT e.event_id,e.displayed_post_id,e.owner_user_id,e.event_kind,e.event_at,e.first_observed_at"
        + (",count(*) OVER () AS _total" if counted else "")
        + filtered() + order + " LIMIT %s"
    )
    # Materialize only the visible keys. The lookahead determines whether
    # there is a next page, but never brings back its body, media or links.
    # Read linked previews once in the same permission snapshot, and send
    # them just once even if forty rows quote the same post.
    query = (prefix + ", " if prefix else "WITH ") + f"""feed_keys AS MATERIALIZED (
        SELECT e.*,row_number() OVER ({order}) AS pos,count(*) OVER () AS candidates
               {_links("e.displayed_post_id")}
        FROM ({page}) e {order} LIMIT %s
    ) """
    fields = POST_COLUMNS + (",e._total" if counted else "") + (f",{pin} AS _pinned" if promote else "")
    pairs = owner and kind == "reply" and args.get("includeParents") == "1"
    if pairs:
        query += _PROFILE_PARENTS
        fields += _PARENT_FIELDS
    related = _feed_previews("context_links" if pairs else "feed_keys")
    query += fields + f""",e."quoteId",e."replyTo",e.candidates AS _candidates,
        CASE WHEN e.pos=1 THEN (SELECT json_agg(c) FROM ({related}) c) END AS _previews
        FROM feed_keys e {POST_JOINS} ORDER BY e.pos"""
    rows = db.execute(query, [*params, limit + 1, limit]).fetchall()
    previews = (rows[0]["_previews"] if rows else None) or ()
    more = bool(rows and rows[0]["_candidates"] > limit)
    if counted:
        total = rows[0]["_total"] if rows else 0
    elif not cursor and needs_count:
        total = count_events() if more else len(rows)
    parents = {p["id"]: iso(p) for p in (rows[0].get("_parents") or ())} if rows else {}
    for row in rows:
        row.pop("_parents", None)
        row.pop("_total", None)
        del row["_candidates"], row["_previews"]
        if row.pop("_pinned", False):
            row["pinned"] = True
        iso(row)
    cursor = None
    if more:
        if promote:
            pin_seen = [rows[0]["id"] if rows[0].get("pinned") else None]
        last = rows[-1]
        anchor = [None, None] if last.get("pinned") else [
            last["archivedAt" if sort == "archived" else "eventAt"], last["eventId"]
        ]
        cursor = base64.urlsafe_b64encode(json.dumps([*anchor, sort, *pin_seen]).encode()).decode()
    _attach_context(db, [*rows, *(p for p in parents.values() if "unavailable" not in p)], previews)
    result = {"posts": rows, "nextCursor": cursor, "total": total}
    if pairs:
        result["parents"] = parents
    return result


def _post(db, pid, event_id=None):
    if not pid:
        return None
    if event_id is not None:
        # Never fall back to a different account's event. This same scoped
        # view is what authorized the selection on the timeline.
        row = db.execute(
            POST_SELECT + " WHERE p.post_id=%s AND e.event_id::text=%s AND e.event_kind='repost'",
            (pid, identifier(event_id)),
        ).fetchone()
        return iso(row) if row else None
    row = db.execute(
        POST_SELECT
        + " WHERE p.post_id=%s ORDER BY (e.event_kind='repost'),e.event_id LIMIT 1",
        (pid,),
    ).fetchone()
    return iso(row) if row else None


REPLY_PAGE_SIZE = 40

# Walk only identifiers, the display event and explicit labels. The heavy
# projection (full text, media, polls, accounts, links) runs once per page.
# The same scoped posts/relations and visibility gates apply at every depth.
# A popular root can make PostgreSQL estimate hundreds of thousands of
# descendants and hash the full source_records JSON history. Keep the
# visibility test and the preferred event lookup local to one ID at a time.
THREAD_KEYS = f"""WITH RECURSIVE thread(id, parent) AS (
    SELECT source_post_id,target_post_id FROM post_relations
    WHERE target_post_id=%s AND relation_type='reply_to'
    UNION
    SELECT r.source_post_id,r.target_post_id FROM thread t JOIN post_relations r
      ON r.target_post_id=t.id AND r.relation_type='reply_to'
)
SELECT t.id,t.parent,l.label,n.unavailable FROM thread t
CROSS JOIN LATERAL (
    SELECT e.event_at,e.event_id,CASE WHEN p.is_stub AND p.availability='unavailable' THEN (
        SELECT c.body->>'_unavailableReason' FROM captured_items c
        WHERE c.post_id=p.post_id AND c.response_id=p.availability_evidence_response_id
          AND c.body->>'replyTo'=t.parent AND c.body->'_unavailable'='true'::jsonb
        LIMIT 1
    ) END AS unavailable
    FROM posts p LEFT JOIN LATERAL (
        SELECT e.event_at,e.event_id FROM timeline_events e
        WHERE e.displayed_post_id=p.post_id
        ORDER BY (e.event_kind='repost'),e.event_id LIMIT 1
    ) e ON true
    WHERE p.post_id=t.id AND (
        (e.event_id IS NOT NULL AND {VISIBLE_LINK}) OR
        (p.is_stub AND p.availability='unavailable'
         AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id))
    )
    LIMIT 1
) n
LEFT JOIN reply_labels l ON l.post_id=t.id AND l.parent_id=t.parent
WHERE n.event_id IS NOT NULL OR n.unavailable IS NOT NULL
ORDER BY n.event_at DESC NULLS LAST,n.event_id DESC"""


def _reply_order(db, pid):
    children, undated = {}, set()
    for node in db.execute(THREAD_KEYS, (pid,)):
        children.setdefault(node["parent"], []).append(node)
        if node["unavailable"]:
            undated.add(node["parent"])
    for parent in undated:
        # Only groups containing a typed tombstone lack a reliable time.
        children[parent].sort(key=lambda node: int(node["id"]), reverse=True)
    groups = {"normal": [], "folded": []}
    seen = {pid}
    stack = [(node, 1, False) for node in reversed(children.get(pid, []))]
    while stack:
        node, depth, folded = stack.pop()
        if node["id"] in seen:
            continue
        seen.add(node["id"])
        # Keep descendants together, without labeling unmarked children.
        folded = folded or node["label"] == "probable_spam"
        groups["folded" if folded else "normal"].append((node, depth))
        stack.extend((n, depth + 1, folded) for n in reversed(children.get(node["id"], [])))
    return groups


def _thread(db, pid, event_id, cursor):
    # The cursor is just a seek position, never a grant. Anchor on two
    # adjacent IDs so new heads and the deletion of one endpoint are safe.
    prefix = f"r1.{pid}.{event_id or '0'}."
    group, previous, following = "normal", "", ""
    if cursor is not None:
        if not cursor.startswith(prefix) or not re.fullmatch(
            r"(normal|folded)\.[0-9]{0,32}\.[0-9]{1,32}", cursor[len(prefix):]
        ):
            raise ValueError("Invalid reply cursor")
        group, previous, following = cursor[len(prefix):].split(".")
    groups = _reply_order(db, pid)
    ordered = groups[group]
    start = 0
    if previous:
        positions = {node["id"]: i for i, (node, _) in enumerate(ordered)}
        if previous in positions:
            start = positions[previous] + 1
        elif following in positions:
            start = positions[following]
        elif ordered:
            raise ValueError("Stale reply cursor")
    end = start + REPLY_PAGE_SIZE
    selected = ordered[start:end]
    ids = [n["id"] for n, _ in selected if not n["unavailable"]]
    lookup = {r["id"]: iso(r) for r in db.execute(RELATED_POSTS, (ids,))} if ids else {}
    replies = []
    for node, depth in selected:
        if node["unavailable"]:
            row = {"id": node["id"], "replyTo": node["parent"], "unavailable": node["unavailable"]}
        else:
            row = lookup.get(node["id"])
            if not row or row["replyTo"] != node["parent"]:
                continue
        if node["label"]:
            row["replyVisibility"] = node["label"]
        replies.append(dict(row, depth=depth))
    next_cursor = None
    if end < len(ordered):
        next_cursor = prefix + f"{group}.{ordered[end-1][0]['id']}.{ordered[end][0]['id']}"
    result = {"replies": replies, "replyCursor": next_cursor, "repliesTruncated": bool(next_cursor)}
    if cursor is None:
        folded = groups["folded"]
        result.update(
            replyTotal=len(groups["normal"]) + len(folded),
            foldedReplyCount=len(folded),
            foldedReplyCursor=prefix + "folded.." + folded[0][0]["id"] if folded else None,
        )
    return result


def detail(db, pid, *, event_id=None, reply_cursor=None):
    if reply_cursor is not None:
        event_filter = " AND e.event_id::text=%s AND e.event_kind='repost'" if event_id is not None else ""
        params = (pid, identifier(event_id)) if event_id is not None else (pid,)
        if db.execute(
            "SELECT 1 FROM timeline_events e JOIN posts p ON e.displayed_post_id=p.post_id "
            "WHERE p.post_id=%s" + event_filter + " LIMIT 1", params,
        ).fetchone() is None:
            return None
        page = _thread(db, pid, event_id, reply_cursor)
        _attach_context(db, [row for row in page["replies"] if "unavailable" not in row])
        return page
    post = _post(db, pid, event_id)
    if not post:
        return None
    page = _thread(db, pid, event_id, None)
    linked = [key for key in (post["replyTo"], post["quoteId"]) if key]
    full = {}
    if linked:
        full = {r["id"]: iso(r) for r in db.execute(RELATED_POSTS, (linked,))}
    parent = full.get(post["replyTo"])
    notice = None
    if not parent and post["replyTo"]:
        reason = db.execute(
            "WITH parent_keys AS (SELECT %s::text id, %s::text child) " + _PARENT_NOTICES,
            (post["replyTo"], post["id"]),
        ).fetchone()
        if reason and reason["unavailable"] in ("deleted", "protected", "suspended", "unavailable"):
            notice = reason["unavailable"]
    visible = [reply for reply in page["replies"] if "unavailable" not in reply]
    _attach_context(db, [parent, *visible] if parent else visible)
    versions = db.execute(
        """SELECT v.version_id::text id, v.full_text AS text,v.rich_text->>'article' article,
           v.observed_at AS "observedAt", v.version_id=p.selected_version_id AS selected,"""
        + _wrapper_column()
        + LOCAL_ATTACHMENTS
        + """ FROM post_versions v JOIN posts p USING(post_id)
             WHERE v.post_id=%s ORDER BY v.version_id DESC""",
        (pid,),
    ).fetchall()
    return {
        "post": post,
        "parent": parent,
        **({"parentUnavailable": notice} if notice else {}),
        "quote": full.get(post["quoteId"]),
        **page,
        "versions": list(map(iso, versions)),
    }


# Derive membership from durable requests, not every user_snapshot. This also
# covers old queues and restored archives without rewriting their evidence.
# A status job for an imported like/bookmark is automatic enrichment.
ARCHIVE_SUBJECTS = f"""
WITH requested AS (
    SELECT user_id,handle,state,true AS tracked FROM targets
    UNION ALL
    SELECT DISTINCT coalesce(j.payload->>'anchorUserId',j.payload->>'userId'),
           j.payload->>'handle',NULL,false
    FROM jobs j WHERE j.job_type IN ('window','timeline') AND j.payload->>'handle' IS NOT NULL
      AND NOT EXISTS (SELECT FROM targets t WHERE t.handle=j.payload->>'handle'
          AND (t.user_id IS NULL OR coalesce(j.payload->>'anchorUserId',j.payload->>'userId',t.user_id)=t.user_id))
), roots AS (
    -- Explicit requests for already archived posts reuse the copy without a job.
    SELECT p.author_user_id AS uid
    FROM site_links l JOIN posts p ON p.post_id=l.target
    WHERE l.kind='status' AND NOT p.is_stub AND p.selected_version_id IS NOT NULL
      AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
    UNION
    SELECT p.author_user_id AS uid
    -- Resolve only explicit single-post requests. Do not build a hash
    -- of the entire posts table for the directory and sidebar.
    FROM jobs j JOIN LATERAL (
        SELECT post_id,author_user_id FROM posts
        WHERE post_id=j.payload->>'id' AND NOT is_stub OFFSET 0
    ) p ON true
    WHERE {_REQUESTED_STATUS}
      AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=p.post_id)
    UNION
    SELECT coalesce(c.body->'owner'->>'id',c.body->'author'->>'id')
    FROM raw_responses r JOIN captured_items c USING(response_id)
    WHERE r.endpoint_name IN ('import','restore','gallery-dl','muse-xkit-fxembed')
      AND (r.endpoint_name<>'muse-xkit-fxembed' OR c.ordinal=0)
      AND c.body->>'kind'<>'reply' AND NOT (c.body ? '_context')
      -- Older imports defaulted a missing kind to original even on replies.
      -- For a repost the explicitly imported subject is its owner.
      AND (c.body->>'replyTo' IS NULL OR c.body->>'kind'='repost')
      AND NOT EXISTS (SELECT FROM exclusions x WHERE x.post_id=c.post_id)
      -- The relation keeps its first response ID across reimports. Check the
      -- actual quoting record in this batch so an independent import still counts.
      AND NOT EXISTS (
          SELECT FROM post_relations q JOIN captured_items src ON src.post_id=q.source_post_id
          WHERE q.target_post_id=c.post_id AND q.relation_type='quote_of'
            AND src.response_id=c.response_id AND src.body->>'quoteId'=c.post_id
      )
), subjects AS (
    SELECT DISTINCT ON (coalesce(user_id,'@'||lower(handle))) user_id,handle,state,tracked
    FROM (
        SELECT user_id,handle,state,tracked FROM requested
        UNION ALL
        SELECT uid,NULL,NULL,false FROM roots WHERE uid IS NOT NULL
    ) matches
    ORDER BY coalesce(user_id,'@'||lower(handle)),tracked DESC,handle
)
"""

# Inspect only a paused target's newest foreground head. Never let a historical
# sweep, a stale owner or a manual pause turn into evidence of suspension.
_SUSPECTED = """a.id IN (
    SELECT t.user_id FROM jobs head JOIN targets t ON t.handle=head.payload->>'handle'
    WHERE t.source='fxembed' AND t.state='paused'
      AND head.job_type='timeline' AND head.payload->>'source'='fxembed'
      AND head.payload->>'backlog' IS DISTINCT FROM 'true'
      AND head.state='paused' AND head.last_error_code='profile_suspected'
      AND head.payload->>'reviewParked'='true'
      AND coalesce(head.payload->>'anchorUserId',head.payload->>'userId')=t.user_id
      AND NOT EXISTS (
          SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id>head.job_id
            AND n.payload->>'source'='fxembed' AND n.payload->>'handle'=t.handle
            AND n.payload->>'backlog' IS DISTINCT FROM 'true')
) AS _suspected"""


def account_status(row):
    """Expose only the status of a visible author. Keep queue metadata internal."""
    suspected = row.pop("_suspected")
    if row["remoteState"] == "suspended":
        status = "suspended"
    elif row["protected"] or row["remoteState"] == "protected":
        status = "protected"
    elif suspected:
        status = "suspected"
    elif row["id"] is None:
        status = "unknown"
    else:
        status = "public"
    row["accountStatus"] = status
    return row


# IDs are decimal strings. Locale-aware text sorting only adds work to
# each author's distinct count (several hundred sorts in a full directory).
_AUTHOR_COUNT = """(SELECT count(DISTINCT displayed_post_id COLLATE "C")::int
                    FROM timeline_events WHERE owner_user_id=a.id)"""


ACCOUNT_SELECT = f"""SELECT {_SUSPECTED},a.id,a.handle,coalesce(a.name,a.handle,a.id) name,a.bio,a.profile,profile_media(a.id,'avatar') avatar,profile_media(a.id,'banner') banner,
    EXISTS (SELECT FROM protected_authors pa WHERE pa.user_id=a.id) AS protected,
    (SELECT reason FROM remote_accounts ra WHERE ra.user_id=a.id AND ra.resolved_at IS NULL ORDER BY observed_at DESC LIMIT 1) AS "remoteState",
    (SELECT count(*)::int FROM displayed_post_issues rp JOIN timeline_events te ON te.displayed_post_id=rp.post_id
       WHERE te.owner_user_id=a.id) AS "unavailablePosts",
    {_AUTHOR_COUNT} count FROM current_authors a"""


def accounts(db, uid=None, *, limit=None):
    if uid is None:
        query = ARCHIVE_SUBJECTS + f"""
            , unavailable AS MATERIALIZED (
                SELECT te.owner_user_id,count(*)::int AS n
                FROM displayed_post_issues rp JOIN timeline_events te ON te.displayed_post_id=rp.post_id
                GROUP BY te.owner_user_id
            )
            SELECT {_SUSPECTED},a.id,coalesce(a.handle,s.handle) AS handle,
                   coalesce(a.name,a.handle,'@'||s.handle,a.id) AS name,
                   a.bio,a.profile,profile_media(a.id,'avatar') AS avatar,profile_media(a.id,'banner') AS banner,
                   (EXISTS (SELECT FROM protected_authors pa WHERE pa.user_id=s.user_id)
                    OR (s.user_id IS NULL AND EXISTS (SELECT FROM remote_accounts ra
                      WHERE ra.handle=lower(s.handle) AND ra.reason='protected' AND ra.resolved_at IS NULL))) AS protected,
                   (SELECT reason FROM remote_accounts ra WHERE ra.resolved_at IS NULL AND
                     (ra.user_id=s.user_id OR (s.user_id IS NULL AND ra.handle=lower(s.handle)
                      AND (ra.user_id IS NULL OR s.state='disabled')))
                     ORDER BY observed_at DESC LIMIT 1) AS "remoteState",
                   coalesce(u.n,0) AS "unavailablePosts",
                   {_AUTHOR_COUNT} AS count,
                   s.tracked AS "isTarget",s.state
            FROM subjects s LEFT JOIN current_authors a ON a.id=s.user_id
            LEFT JOIN unavailable u ON u.owner_user_id=s.user_id
        """
        if limit is not None:
            rows = db.execute(query + " ORDER BY count DESC,a.id,lower(s.handle) LIMIT %s", (limit,))
        else:
            rows = db.execute(query + " ORDER BY lower(coalesce(a.handle,s.handle)) NULLS LAST,a.id")
        return [account_status(row) for row in rows]
    # Resolve one authorized account first. Pull rich text only for that
    # account, not for every post in the feed. Pre-079 captures kept the
    # profile inside their source record. Accept only the same visible post
    # and author from that response, never a quoted author or another UID.
    match, params = _identity("a", uid, historical=True)
    row = db.execute(
        "WITH matched_author AS (" + ACCOUNT_SELECT + " WHERE " + match + """ LIMIT 1)
        SELECT a.*,b.biography AS _biography, CASE WHEN b.raw_profile='{}'::jsonb THEN (
            SELECT sr.body->'author'
            FROM xarchive.source_records sr JOIN posts p ON p.post_id=sr.post_id
            WHERE sr.response_id=b.response_id AND sr.provider IN ('fxembed','muse-xkit-fxembed')
              AND p.author_user_id=a.id AND sr.body #>> '{author,id}'=a.id
              AND sr.body #>> '{author,protected}' IS DISTINCT FROM 'true'
            ORDER BY sr.ordinal LIMIT 1
        ) ELSE b.raw_profile END AS _snapshot
        FROM matched_author a LEFT JOIN LATERAL (""" + VISIBLE_BIO + ") b ON true",
        params,
    ).fetchone()
    return enrich_account(account_status(row)) if row else None

"""Share authorized rows within a single SELECT. No cross-request identity cache."""

from .fx_profile import VISIBLE_BIO, VISIBLE_NAME


# site_reader.posts applies all grants, exclusions, private repost and visibility
# checks. Repeating that view within each author/quote join can make the planner
# rescan a member's entire archive for every result. Keep permission checks in
# the current statement snapshot, with the same constraints as 062/076/079/082.
def _scope(focus="", subset="", events="site_reader.event_candidates", author=""):
    return f"""
WITH RECURSIVE {focus}posts AS MATERIALIZED (
    SELECT post_id,author_user_id,selected_version_id,source_created_at,
           is_stub,availability,availability_evidence_response_id
    FROM site_reader.posts {subset}
), timeline_events AS MATERIALIZED (
    SELECT e.* FROM {events} e JOIN posts p ON p.post_id=e.displayed_post_id
), current_authors AS MATERIALIZED (
    SELECT a.id,a.handle,({VISIBLE_NAME}) AS name,b.biography AS bio,
           CASE WHEN EXISTS (SELECT FROM xarchive.site_users v
                             WHERE v.id=site_reader.viewer() AND (v.role='admin' OR v.can_view_protected))
                THEN a.profile ELSE u.fx_profile END AS profile
    FROM xarchive.current_authors a JOIN xarchive.users u ON u.user_id=a.id
    LEFT JOIN LATERAL ({VISIBLE_BIO}) b ON true
    WHERE {author}a.id IN (SELECT uid FROM site_reader.subjects UNION ALL SELECT author_user_id FROM posts)
), post_relations AS (
    SELECT r.* FROM xarchive.post_relations r
    WHERE r.target_post_id IN (SELECT post_id FROM posts)
      AND r.source_post_id IN (SELECT post_id FROM posts)
), media_variants AS (
    SELECT mv.* FROM xarchive.media_variants mv
    WHERE NOT EXISTS (SELECT FROM xarchive.site_hidden_media h
                      WHERE h.owner_id=site_reader.viewer() AND h.variant_id=mv.variant_id)
      AND EXISTS (SELECT FROM xarchive.media_slots s JOIN xarchive.post_versions v
                  ON v.version_id=s.post_version_id WHERE s.slot_id=mv.slot_id
                  AND v.post_id IN (SELECT post_id FROM posts))
)
"""


# Limit the input to the same authorization views. A grant to a repost
# also allows the original author's profile, even when their own timeline
# has no visible events. A feed needs the authorized pin and one level of
# parent/quote context, never just the requested author's own posts.
_OWNER = """focus_events AS MATERIALIZED (
    SELECT e.* FROM site_reader.event_candidates e WHERE e.owner_user_id=%s
), wanted AS MATERIALIZED (
    SELECT displayed_post_id AS post_id FROM focus_events
    UNION """
_FEED_KEYS = _OWNER + """SELECT r.target_post_id FROM xarchive.post_relations r
            JOIN focus_events f ON f.displayed_post_id=r.source_post_id
            WHERE r.relation_type IN ('quote_of','reply_to')
    UNION SELECT post_id FROM xarchive.profile_pins WHERE user_id=%s
), """
_FEED = _scope(_FEED_KEYS, "JOIN wanted USING(post_id)", "focus_events")
# Include granted events for the direct parents and their own linked previews,
# never an unscoped event or a recursive walk of the archive.
_REPLY_FEED = _scope(
    _FEED_KEYS + """context_ids AS MATERIALIZED (
        SELECT post_id FROM wanted
        UNION SELECT r.target_post_id FROM xarchive.post_relations r
          JOIN wanted w ON w.post_id=r.source_post_id WHERE r.relation_type IN ('quote_of','reply_to')
    ), """,
    "JOIN context_ids USING(post_id)",
)
_ACCOUNT = _scope(
    _OWNER + """SELECT post_id FROM xarchive.posts WHERE author_user_id=%s
), """,
    "JOIN wanted USING(post_id)", "focus_events", "a.id=%s AND ",
)
_SCOPE = _scope()


class Reader:
    """Only for feed, post detail and account projections, never for media delivery."""

    def __init__(self, db, *, owner=None, profile=False, parents=False):
        self.db = db
        self.scope = _SCOPE
        self.params = ()
        if owner and owner.isascii() and owner.isdigit():
            self.scope = _ACCOUNT if profile else _REPLY_FEED if parents else _FEED
            self.params = (owner,) * (3 if profile else 2)

    def execute(self, sql, params=None):
        sql = sql.lstrip()
        if sql.startswith("WITH RECURSIVE "):
            sql = ", " + sql.removeprefix("WITH RECURSIVE ")
        elif sql.startswith("WITH "):
            sql = ", " + sql.removeprefix("WITH ")
        if not sql.startswith(("SELECT ", ", ")):
            raise ValueError("Unexpected scoped read")
        if self.params:
            params = self.params + tuple(params or ())
        return self.db.execute(self.scope + sql, params)

"""Share authorized rows within a single SELECT. No cross-request identity cache."""

from .fx_profile import VISIBLE_BIO, VISIBLE_NAME

# site_reader.posts applies all grants, exclusions, private repost and visibility
# checks. Repeating that view within each author/quote join can make the planner
# rescan a member's entire archive for every result. Keep permission checks in
# the current statement snapshot, with the same constraints as 062/076/079/082.
_SCOPE = f"""
WITH RECURSIVE posts AS MATERIALIZED (
    SELECT post_id,author_user_id,selected_version_id,source_created_at,
           is_stub,availability,availability_evidence_response_id
    FROM site_reader.posts
), timeline_events AS MATERIALIZED (
    SELECT e.* FROM site_reader.event_candidates e JOIN posts p ON p.post_id=e.displayed_post_id
), current_authors AS MATERIALIZED (
    SELECT a.id,a.handle,({VISIBLE_NAME}) AS name,b.biography AS bio,
           CASE WHEN EXISTS (SELECT FROM xarchive.site_users v
                             WHERE v.id=site_reader.viewer() AND (v.role='admin' OR v.can_view_protected))
                THEN a.profile ELSE u.fx_profile END AS profile
    FROM xarchive.current_authors a JOIN xarchive.users u ON u.user_id=a.id
    LEFT JOIN LATERAL ({VISIBLE_BIO}) b ON true
    WHERE a.id IN (SELECT uid FROM site_reader.subjects UNION ALL SELECT author_user_id FROM posts)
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


class Reader:
    """Only for feed, post detail and account projections, never for media delivery."""

    def __init__(self, db):
        self.db = db

    def execute(self, sql, params=None):
        sql = sql.lstrip()
        if sql.startswith("WITH RECURSIVE "):
            sql = ", " + sql.removeprefix("WITH RECURSIVE ")
        elif sql.startswith("WITH "):
            sql = ", " + sql.removeprefix("WITH ")
        if not sql.startswith(("SELECT ", ", ")):
            raise ValueError("Unexpected scoped read")
        return self.db.execute(_SCOPE + sql, params)

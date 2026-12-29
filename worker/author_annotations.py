"""Reader-owned names and on-demand changes from visible X observations."""

import re

from flask import abort

from .fx_profile import VISIBLE_PROFILE


def aliases(db, user):
    """Session-only data. Never include these in directory or parked user records."""
    if not user:
        return {}
    notes = {
        row["user_id"]: row["alias"]
        for row in db.execute(
            "SELECT user_id,alias FROM xarchive.site_author_aliases WHERE owner_id=%s",
            (user["id"],),
        )
    }
    if not notes or user["role"] == "admin":
        return notes
    db.execute("SELECT set_config('xarchive.viewer',%s,true)", (str(user["id"]),))
    return {
        row["id"]: notes[row["id"]]
        for row in db.execute(
            "SELECT id FROM site_reader.current_authors WHERE id=ANY(%s)", (list(notes),)
        )
    }


def save(db, owner, uid, data):
    alias = data.get("alias")
    if (
        data.keys() != {"alias"}
        or not isinstance(alias, str)
        or len(alias) > 50
        or re.search(r"[\x00-\x1f\x7f-\x9f\u2028-\u202e\u2066-\u2069\ud800-\udfff]", alias)
    ):
        raise ValueError("备注最多 50 个字，请使用单行文本。")
    alias = alias.strip()
    # current_authors resolves to the granted view for a regular member.
    if not db.execute("SELECT 1 FROM current_authors WHERE id=%s", (uid,)).fetchone():
        abort(404)
    if alias:
        db.execute(
            """INSERT INTO xarchive.site_author_aliases(owner_id,user_id,alias) VALUES (%s,%s,%s)
                 ON CONFLICT (owner_id,user_id) DO UPDATE SET alias=excluded.alias
                 WHERE site_author_aliases.alias IS DISTINCT FROM excluded.alias""",
            (owner, uid, alias),
        )
    else:
        db.execute(
            "DELETE FROM xarchive.site_author_aliases WHERE owner_id=%s AND user_id=%s",
            (owner, uid),
        )
    return {"id": uid, "alias": alias}


# Collapse *consecutive* equal values only, after filtering private observations.
# Missing fields carry forward independently. An explicitly empty bio clears it.
# Number from the first observation so new captures never shift older pages.
_VERSIONS = f"""
WITH observed AS (
    SELECT snapshot_id,response_id,observed_at,display_name,biography,private_profile,NULL::bigint revision
    FROM xarchive.user_snapshots WHERE user_id=%(uid)s
    UNION ALL
    SELECT s.snapshot_id,s.response_id,s.observed_at,e.display_name,e.biography,e.private_profile,e.revision
    FROM xarchive.user_snapshots s JOIN xarchive.user_snapshot_edits e USING(snapshot_id)
    WHERE s.user_id=%(uid)s
), visible AS (
    SELECT s.*,count(s.display_name) OVER w AS names,count(s.biography) OVER w AS bios
    FROM observed s JOIN xarchive.raw_responses r USING(response_id)
    WHERE (s.display_name IS NOT NULL OR s.biography IS NOT NULL) AND {VISIBLE_PROFILE}
    WINDOW w AS (ORDER BY s.snapshot_id,s.revision NULLS LAST)
), filled AS (
    SELECT snapshot_id,revision,observed_at,
        max(display_name) OVER (PARTITION BY names) AS name,
        max(biography) OVER (PARTITION BY bios) AS bio
    FROM visible
), changes AS (
    SELECT observed_at,name,bio,lag(name) OVER w AS prior_name,lag(bio) OVER w AS prior_bio,
           row_number() OVER w AS ordinal
    FROM filled WINDOW w AS (ORDER BY snapshot_id,revision NULLS LAST)
), versions AS (
    SELECT observed_at,name,bio,row_number() OVER (ORDER BY ordinal) AS version
    FROM changes WHERE name IS DISTINCT FROM prior_name OR bio IS DISTINCT FROM prior_bio
)
SELECT observed_at,name,bio,version FROM versions WHERE version<%(before)s
ORDER BY version DESC LIMIT 20
"""


def history(db, uid, before):
    if before is not None and not re.fullmatch("[1-9][0-9]{0,17}", before):
        raise ValueError("无效的资料版本。")
    if not db.execute("SELECT 1 FROM current_authors WHERE id=%s", (uid,)).fetchone():
        abort(404)
    rows = db.execute(_VERSIONS, {"uid": uid, "before": int(before) if before else 2**63 - 1}).fetchall()
    for row in rows:
        row["observedAt"] = row.pop("observed_at").isoformat()
    next_page = rows[-1]["version"] if rows and rows[-1]["version"] > 1 else None
    return {"versions": rows, "next": next_page}

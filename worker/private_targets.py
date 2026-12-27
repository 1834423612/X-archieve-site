"""Current, explicitly evidenced subjects for a user-initiated private lookup."""

import re

from .evidence import is_recommendation

# Rank all manual jobs before filtering errors. A later public success, pause,
# deletion or ambiguous failure supersedes an older private observation.
_CANDIDATES = """
WITH manual AS (
    SELECT job_id,job_type,payload,state,last_error_code,updated_at,
           CASE WHEN job_type='timeline' THEN lower(payload->>'handle')
                ELSE payload->>'id' END AS target
    FROM jobs
    WHERE job_type IN ('timeline','status') AND payload->>'source'='fxembed'
      AND parent_job_id IS NULL AND NOT starts_with(dedupe_key,'enrich:')
      AND NOT payload ?| ARRAY['mark','recoveryRoute','replyQueue']
      AND payload->>'backlog' IS DISTINCT FROM 'true'
), latest AS (
    SELECT DISTINCT ON (job_type,target) * FROM manual
    ORDER BY job_type,target,updated_at DESC,job_id DESC
)
SELECT j.*,t.user_id AS tracked_uid,a.user_id AS observed_uid,p.author_user_id AS author_uid
FROM latest j
LEFT JOIN targets t ON j.job_type='timeline' AND t.handle=j.target
LEFT JOIN remote_accounts a ON a.handle=t.handle
    AND (a.resolved_at IS NULL OR a.resolved_at>=j.updated_at)
LEFT JOIN posts p ON j.job_type='status' AND p.post_id=j.target
LEFT JOIN remote_posts r ON r.post_id=p.post_id
LEFT JOIN source_progress s ON s.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
WHERE j.state='paused' AND (%(id)s::text IS NULL OR j.job_id::text=%(id)s)
  AND NOT EXISTS(SELECT FROM exclusions e WHERE e.post_id IN
      (j.payload->>'id',j.payload->>'anchorPostId'))
  AND (
    (j.job_type='timeline' AND t.source='fxembed' AND t.state<>'disabled'
      AND j.last_error_code IN ('profile_protected','profile_login_required')
      AND j.target ~ '^[a-z0-9_]{1,15}$'
      AND (a.handle IS NULL OR (a.reason='protected' AND a.resolved_at IS NULL)))
    OR
    (j.job_type='status' AND j.last_error_code IN ('post_protected','post_login_required')
      AND j.target ~ '^[1-9][0-9]{0,31}$'
      AND s.endpoint IS NULL AND s.cursor IS NULL AND coalesce(s.pages,0)=0
      AND (r.post_id IS NULL OR (r.reason='restricted' AND r.resolved_at IS NULL))
      AND NOT EXISTS (SELECT FROM targets d WHERE d.state='disabled'
          AND d.user_id=coalesce(p.author_user_id,j.payload->>'privateUid'))
      AND NOT EXISTS (SELECT FROM remote_accounts b WHERE b.reason='suspended'
          AND b.resolved_at IS NULL AND b.user_id=coalesce(p.author_user_id,j.payload->>'privateUid')))
  )
ORDER BY j.updated_at DESC,j.job_id DESC
"""


def _candidates(db, job_id=None):
    for row in db.execute(_CANDIDATES, {"id": job_id}):
        payload = row["payload"]
        if is_recommendation(payload):
            continue
        ids = [
            row["tracked_uid"],
            row["observed_uid"],
            row["author_uid"],
            payload.get("privateUid"),
        ]
        if row["job_type"] == "timeline":
            ids.extend([payload.get("anchorUserId"), payload.get("userId")])
        known = [value for value in ids if value is not None]
        if (
            any(
                not isinstance(value, str) or not re.fullmatch("[1-9][0-9]{0,31}", value)
                for value in known
            )
            or len(set(known)) > 1
        ):
            continue
        yield {
            "id": str(row["job_id"]),
            "kind": row["job_type"],
            "target": row["target"],
            "uid": known[0] if known else None,
            "reason": row["last_error_code"].split("_", 1)[1],
            "observedAt": row["updated_at"].isoformat(),
        }


def list_targets(db):
    return list(_candidates(db))


def lookup(db, job_id):
    """Re-evaluate eligibility at execution and again before committing results."""
    if not isinstance(job_id, str) or not re.fullmatch("[1-9][0-9]{0,18}", job_id):
        return None
    return next(_candidates(db, job_id), None)

"""Manual subjects with an explicit restriction or a public review awaiting consent."""

import re

from .evidence import is_recommendation
from .provider_limit import MIRROR, OFFICIAL, POOL

# Start from the few paused subjects and reject them if ANY newer manual
# observation exists, even a public success or an ambiguous failure. Do not
# sort all completed timeline payloads on every dashboard poll.
_CANDIDATES = """
WITH manual AS NOT MATERIALIZED (
    SELECT job_id,job_type,payload,state,last_error_code,updated_at,
           CASE WHEN job_type='timeline' THEN lower(payload->>'handle')
                ELSE payload->>'id' END AS target
    FROM jobs
    WHERE job_type IN ('timeline','status') AND payload->>'source'='fxembed'
      AND parent_job_id IS NULL AND NOT starts_with(dedupe_key,'enrich:')
      AND NOT payload ?| ARRAY['mark','recoveryRoute','replyQueue']
      AND payload->>'backlog' IS DISTINCT FROM 'true'
)
SELECT j.*,t.user_id AS tracked_uid,t.capture_policy,a.user_id AS observed_uid,p.author_user_id AS author_uid
FROM manual j
LEFT JOIN targets t ON j.job_type='timeline' AND t.handle=j.target
LEFT JOIN remote_accounts a ON a.handle=t.handle
    AND (a.resolved_at IS NULL OR a.resolved_at>=j.updated_at)
LEFT JOIN posts p ON j.job_type='status' AND p.post_id=j.target
LEFT JOIN remote_posts r ON r.post_id=p.post_id
LEFT JOIN source_progress s ON s.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
WHERE j.state='paused' AND (%(id)s::text IS NULL OR j.job_id::text=%(id)s)
  AND NOT EXISTS (SELECT FROM manual n WHERE n.job_type=j.job_type AND n.target=j.target
      AND (n.updated_at,n.job_id)>(j.updated_at,j.job_id))
  AND NOT EXISTS(SELECT FROM exclusions e WHERE e.post_id IN
      (j.payload->>'id',j.payload->>'anchorPostId'))
  AND NOT j.payload ?| ARRAY['replyRechecks','replyHandle','replyOwnerId']
  AND (j.last_error_code<>'sources_forbidden' OR (
      NOT j.payload ?| ARRAY['anchorPostId','privateUid','loginRequired','requiresLogin',
                             'cursor','mirrorIssuer','replyTraversal','checkpointOwner']
      AND j.payload->>'mirrorCursor' IS DISTINCT FROM 'true'
      AND s.endpoint IS NULL AND s.cursor IS NULL AND coalesce(s.pages,0)=0
      AND public_hold_until(j.payload) IS NULL
      AND a.handle IS NULL AND r.post_id IS NULL
      AND (p.post_id IS NULL OR p.availability IN ('unknown','available'))
      AND NOT EXISTS (SELECT FROM private_fx_items i
                      WHERE i.post_id=j.payload->>'id' AND i.job_id<>j.job_id)
      AND NOT EXISTS (SELECT FROM targets d WHERE d.state='disabled'
                      AND d.user_id=public_job_owner(j.payload))
      AND NOT EXISTS (SELECT FROM remote_accounts b WHERE b.resolved_at IS NULL
                      AND b.user_id=public_job_owner(j.payload))
  ))
  AND (
    (j.job_type='timeline' AND t.source='fxembed' AND t.state<>'disabled'
      AND j.last_error_code IN ('profile_protected','profile_login_required','sources_forbidden')
      AND j.target ~ '^[a-z0-9_]{1,15}$'
      AND (a.handle IS NULL OR (a.reason='protected' AND a.resolved_at IS NULL)))
    OR
    (j.job_type='status' AND j.last_error_code IN ('post_protected','post_login_required','sources_forbidden')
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


def _consistent_review(job_id, review):
    """An HTTP code alone cannot authorize a lookup or prove an account is private."""
    if not isinstance(review, dict) or type(review.get("job")) is not int or review["job"] != job_id:
        return False
    tried, denied = review.get("tried"), review.get("denied")
    if not isinstance(tried, list) or not isinstance(denied, list):
        return False
    if not all(isinstance(source, str) for source in tried + denied):
        return False
    agreed = set(denied)
    return (
        OFFICIAL in agreed
        and agreed <= {OFFICIAL, MIRROR, POOL}
        and 2 <= len(agreed) == len(denied) == len(tried)
        and agreed == set(tried)
    )


def _candidates(db, job_id=None):
    for row in db.execute(_CANDIDATES, {"id": job_id}):
        payload = row["payload"]
        if is_recommendation(payload):
            continue
        review = row["last_error_code"] == "sources_forbidden"
        if review and not _consistent_review(row["job_id"], payload.get("publicReview")):
            continue
        ids = [
            row["tracked_uid"],
            row["observed_uid"],
            row["author_uid"],
            payload.get("privateUid"),
        ]
        if row["job_type"] == "timeline" or review:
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
            "capturePolicy": row["capture_policy"] or {},
            "id": str(row["job_id"]),
            "kind": row["job_type"],
            "target": row["target"],
            "uid": known[0] if known else None,
            "reason": "sources_forbidden" if review else row["last_error_code"].split("_", 1)[1],
            "observedAt": row["updated_at"].isoformat(),
        }


def list_targets(db):
    return list(_candidates(db))


def lookup(db, job_id):
    """Re-evaluate eligibility at execution and again before committing results."""
    if not isinstance(job_id, str) or not re.fullmatch("[1-9][0-9]{0,18}", job_id):
        return None
    return next(_candidates(db, job_id), None)

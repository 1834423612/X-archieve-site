"""Verify public account identity before closing a failing timeline."""

from . import pending, sources
from .ingest import guard

CODES = ("profile_suspected", "profile_suspended")


def due(job, progress):
    p = job["payload"]
    error = job.get("last_error_code") or ""
    if (
        p.get("source") != "fxembed"
        or job.get("_poolLease")
        or job.get("_mirrorLease")
        or any(key in p for key in ("mark", "privateUid", "requiresLogin", "loginRequired", "sourceRefused"))
    ):
        return False
    # A broken continuation says little about the account. Check the public
    # head once after three failures, not each recovery sweep or old cursor.
    return (
        error in CODES
        or p.get("reviewParked")
        or (
            ((job.get("attempts") == 4 and error.startswith("http_5"))
             or (error == "profile_unconfirmed" and (p.get("anchorUserId") or p.get("userId"))))
            and not p.get("backlog")
            and not p.get("recoveryRoute")
            and not progress.get("cursor")
            and not progress.get("pages")
        )
    )


_PUBLIC = """t.source='fxembed'
    AND NOT EXISTS (SELECT FROM protected_authors p WHERE p.user_id=t.user_id OR p.handle=t.handle)
    AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.reason='protected'
           AND a.resolved_at IS NULL AND (a.user_id=t.user_id OR a.handle=t.handle))
    AND NOT EXISTS (SELECT FROM private_fx_runs r WHERE r.target_uid=t.user_id
                   OR (r.kind='timeline' AND r.subject=t.handle))"""

# A parked history job inherits the head's error. It is not a second check.
# Only the current, bound head can contribute evidence, even after an upgrade.
_PARKED_HEAD = """j.job_type='timeline' AND j.state='paused' AND j.last_error_code='profile_suspected'
    AND j.payload->>'source'='fxembed' AND j.payload->>'reviewParked'='true'
    AND j.payload->>'handle'=t.handle
    AND coalesce(j.payload->>'anchorUserId',j.payload->>'userId')=t.user_id
    AND coalesce(j.payload->>'userId',t.user_id)=t.user_id
    AND j.payload->>'backlog' IS DISTINCT FROM 'true'
    AND NOT j.payload ?| ARRAY['mark','privateUid','requiresLogin','loginRequired','sourceRefused']
    AND NOT EXISTS (SELECT FROM private_fx_progress p WHERE p.job_id=j.job_id)
    AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id>j.job_id
         AND n.payload->>'handle'=t.handle AND n.payload->>'source'='fxembed'
         AND n.payload->>'backlog' IS DISTINCT FROM 'true')"""


def permitted(db, handle, uid, *, lock=False):
    return db.execute(
        """SELECT FROM targets t WHERE t.handle=%s AND t.user_id=%s
           AND t.state IN ('ready','syncing','waiting','paused') AND """ + _PUBLIC
        + (" FOR UPDATE OF t" if lock else ""),
        (handle, uid),
    ).fetchone() is not None


def schedule_rechecks(db):
    """One delayed check per parked public head through normal leases and limits."""
    # jobs_stranded_source_idx narrows this to paused profile suspects.
    db.execute(
        """WITH due AS (
             SELECT j.job_id FROM jobs j JOIN targets t ON t.handle=j.payload->>'handle'
             WHERE j.attempts>0 AND t.state='paused' AND j.run_after<=now()
               AND j.updated_at<=now()-interval '15 minutes'
               AND NOT j.payload ? 'reviewRetried'
               AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=j.payload->>'anchorPostId')
               AND """ + _PARKED_HEAD + " AND " + _PUBLIC + """
             ORDER BY j.job_id LIMIT 8 FOR UPDATE OF j,t SKIP LOCKED
           ), queued AS (
             UPDATE jobs j SET state='ready',updated_at=now(),
                attempts=least(attempts,max_attempts-1),
                payload=payload||'{"reviewRetried":true}'::jsonb
             FROM due WHERE j.job_id=due.job_id RETURNING j.payload->>'handle' AS handle
           ) UPDATE targets t SET state='syncing' FROM queued q WHERE t.handle=q.handle"""
    )


def probe(db, name, uid):
    if not permitted(db, name, uid):
        raise sources.SourceError("No longer a public owner", "profile_mismatch")
    try:
        return sources.check_bound_profile(name, uid)
    except sources.SourceError as exc:
        if exc.code in CODES:
            exc.reviewed_owner = (name, uid)
        raise


def park(db, job, name, uid, code):
    """Call after locking and validating the current, public target."""
    db.execute(
        """UPDATE jobs SET payload=payload||'{"reviewParked":true}'::jsonb
           WHERE job_id=%s""",
        (job["job_id"],),
    )
    parked = db.execute(
        """UPDATE jobs j SET state='paused',last_error_code=%s,updated_at=clock_timestamp(),
                   payload=(payload-'forceNext')||'{"reviewParked":true}'::jsonb
             WHERE j.job_type='timeline' AND j.state='ready' AND j.payload->>'source'='fxembed'
               AND j.payload->>'handle'=%s AND public_job_owner(j.payload)=%s
               AND NOT j.payload ?| ARRAY['privateUid','requiresLogin','loginRequired','mark','sourceRefused']
               AND NOT EXISTS (SELECT FROM private_fx_progress p WHERE p.job_id=j.job_id)""",
        (code, name, uid),
    ).rowcount
    if parked:
        db.execute(
            """UPDATE targets SET state='paused' WHERE handle=%s AND user_id=%s
                      AND state IN ('ready','syncing','waiting')""",
            (name, uid),
        )


def confirm_suspension(db, name, uid, *, job_id=None):
    """Manual confirmation or a repeated probe for this exact parked head."""
    guard(db)
    if not permitted(db, name, uid):
        return False
    confirmed = db.execute(
        """INSERT INTO remote_accounts(handle,user_id,reason)
           SELECT t.handle,t.user_id,'suspended' FROM targets t WHERE t.handle=%s AND t.user_id=%s
             AND t.state='paused' AND EXISTS (
               SELECT FROM jobs j WHERE (%s::bigint IS NULL OR j.job_id=%s)
                 AND """ + _PARKED_HEAD + """)
           ON CONFLICT(handle) DO UPDATE SET reason='suspended',observed_at=clock_timestamp(),
             resolved_at=NULL,user_id=excluded.user_id
           WHERE remote_accounts.user_id=excluded.user_id OR remote_accounts.resolved_at IS NOT NULL
           RETURNING user_id""",
        (name, uid, job_id, job_id),
    ).fetchone()
    if not confirmed:
        return False
    pending.stop_target(db, name, uid)
    pending.retire(db)
    return True


def recover(db, name, uid, job, payload):
    """Only release siblings parked by this check, never a user's manual pause."""
    if not permitted(db, name, uid):
        raise sources.SourceError("Owner changed during review", "profile_mismatch")
    payload.pop("reviewParked", None)
    payload.pop("reviewRetried", None)
    db.execute(
        """UPDATE targets SET state=CASE WHEN EXISTS (SELECT FROM jobs j WHERE j.state='paused'
                      AND j.payload->>'handle'=%s AND j.payload->>'reviewParked'='true'
                      AND j.payload->>'backlog' IS DISTINCT FROM 'true') THEN 'syncing' ELSE 'waiting' END
                  WHERE handle=%s AND user_id=%s AND state='paused'""",
        (name, name, uid),
    )
    db.execute("UPDATE jobs SET payload=payload-'reviewParked'-'reviewRetried' WHERE job_id=%s", (job["job_id"],))
    db.execute(
        """UPDATE jobs j SET state='ready',attempts=0,updated_at=clock_timestamp(),
               last_error_code=NULL,payload=payload-'reviewParked'-'reviewRetried'-'publicHandoff'
           WHERE j.job_type='timeline' AND j.state='paused' AND j.payload->>'source'='fxembed'
             AND j.payload->>'handle'=%s AND public_job_owner(j.payload)=%s
             AND j.payload->>'reviewParked'='true' AND j.last_error_code=ANY(%s)
             AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline'
                    AND n.job_id>j.job_id AND n.payload->>'handle'=j.payload->>'handle'
                    AND n.payload->>'backlog' IS DISTINCT FROM 'true'
                    AND j.payload->>'backlog' IS DISTINCT FROM 'true')""",
        (name, uid, list(CODES)),
    )

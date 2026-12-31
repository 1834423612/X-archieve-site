"""Eligibility shared by the public queue and its manual controls."""

# A completed or active replacement for the same first page supersedes an
# exhausted copy. Never hide a saved cursor, a private job or a manual pause.
SUPERSEDED = """CASE
    WHEN j.job_type='timeline' AND j.state='paused' AND j.payload ? 'unreadExhausted'
         AND j.payload->>'backlog' IS DISTINCT FROM 'true' AND j.payload->>'anchorUserId' IS NOT NULL
         AND j.last_error_code IS DISTINCT FROM 'manual_pause'
    THEN EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id>j.job_id
              AND n.payload->>'handle'=j.payload->>'handle' AND n.payload->>'source'='fxembed'
              AND n.payload->>'backlog' IS DISTINCT FROM 'true'
              AND coalesce(n.payload->>'anchorUserId',n.payload->>'userId')=j.payload->>'anchorUserId'
              AND NOT n.payload ?| ARRAY['privateUid','mark','loginRequired','requiresLogin'])
    WHEN j.job_type='timeline' AND j.state='paused' AND j.payload->>'reviewParked'='true'
         AND j.payload->>'backlog'='true' AND j.last_error_code IN ('profile_suspended','profile_suspected')
    THEN EXISTS (SELECT FROM jobs head WHERE head.job_type='timeline'
              AND head.payload->>'handle'=j.payload->>'handle' AND head.payload->>'reviewParked'='true'
              AND head.payload->>'backlog' IS DISTINCT FROM 'true'
              AND head.state IN ('ready','leased','paused')
              AND public_job_owner(head.payload)=public_job_owner(j.payload))
    WHEN j.job_type='timeline' AND j.state='dead_letter'
       AND j.payload->>'backlog'='true' AND j.payload->>'anchorUserId' IS NOT NULL
       AND NOT coalesce(j.payload->'pool' ? 'next',false)
       AND NOT EXISTS (SELECT FROM source_progress old WHERE
            old.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed' AND old.cursor IS NOT NULL)
    THEN EXISTS (
        SELECT FROM jobs n LEFT JOIN source_progress sp2
           ON sp2.scope=coalesce(n.payload->>'scope',n.job_id::text)||':fxembed'
         WHERE n.job_type='timeline' AND n.job_id>j.job_id
           AND (n.state IN ('ready','leased','succeeded') OR n.payload->>'reviewParked'='true')
           AND n.payload->>'handle'=j.payload->>'handle' AND n.payload->>'source'='fxembed'
           AND coalesce(n.payload->>'anchorUserId',n.payload->>'userId')=j.payload->>'anchorUserId'
           AND coalesce(n.payload->>'recoveryRoute',n.payload->>'profileRoute','replies')
               =coalesce(j.payload->>'recoveryRoute',j.payload->>'profileRoute','replies')
           AND coalesce(n.payload->>'byHandle','false')=coalesce(j.payload->>'byHandle','false')
           AND sp2.cursor IS NULL)
    ELSE false END"""

# The task row is also the provenance for archive membership, children and
# exports. Close it in place, separate from both the retry queue and successes.
# A manual snapshot is a new, explicit one-post request, never an automatic
# conversation retry. Only a soft missing observation permits this exception.
SUSPENDED = """EXISTS (SELECT FROM remote_accounts ban
    WHERE ban.reason='suspended' AND ban.resolved_at IS NULL AND ban.user_id IS NOT NULL
      AND ban.user_id=coalesce(j.payload->>'anchorUserId',j.payload->>'userId',
          j.payload->>'checkpointOwner',
          CASE WHEN j.job_type='status' THEN (SELECT a.author_user_id FROM posts a
              WHERE a.post_id=j.payload->>'id') ELSE (SELECT t.user_id FROM targets t
              WHERE t.handle=j.payload->>'handle') END))"""

TERMINAL = """j.job_type IN ('timeline','status') AND j.payload->>'source'='fxembed'
    AND j.last_error_code IS DISTINCT FROM 'manual_pause'
    AND NOT (j.job_type='status' AND NOT j.payload ?| ARRAY['replyQueue','replyRechecks']
             AND coalesce(j.last_error_code IN ('post_login_required','post_protected'),false))
    AND NOT j.payload ?| ARRAY['privateUid','loginRequired','requiresLogin']
    AND (
      (j.job_type='status' AND EXISTS (
          SELECT FROM remote_posts r WHERE r.post_id=j.payload->>'id' AND r.resolved_at IS NULL
            AND NOT (r.reason='unavailable' AND j.payload->>'manualSnapshot' IS NOT DISTINCT FROM 'true'
                     AND j.state IN ('ready','leased') AND NOT j.payload ?| ARRAY['replyQueue','replyRechecks'])))
      OR (j.job_type='timeline' AND NOT j.payload ? 'anchorUserId' AND EXISTS (
          SELECT FROM remote_posts r WHERE r.post_id=j.payload->>'anchorPostId' AND r.resolved_at IS NULL))
      OR (j.job_type='status' AND j.payload ? 'replyQueue'
           AND j.last_error_code IS NOT DISTINCT FROM 'root_author_mismatch')
      OR (""" + SUSPENDED + """))
    AND NOT EXISTS (SELECT FROM private_fx_runs pr WHERE pr.job_id=j.job_id)
    AND NOT EXISTS (SELECT FROM private_fx_progress pp WHERE pp.job_id=j.job_id)"""

HIDDEN = """j.payload ? 'retiredReason' OR (j.state<>'succeeded' AND (""" + TERMINAL + """))
    OR (""" + SUPERSEDED + """)"""


# Compute evidence for each bound identity once, not with a full job scan
# per historical tab. An old check cannot satisfy an unrelated future scan.
COVERAGE_CHECKS = """LEFT JOIN (
    WITH owners AS (
        SELECT job_id,target AS handle,uid,head
        FROM collection_history WHERE mode='timeline' AND provider='fxembed' AND uid IS NOT NULL
        UNION ALL
        SELECT job_id,payload->>'handle',payload->>'anchorUserId',false
        FROM jobs WHERE job_type='timeline' AND state<>'succeeded'
            AND payload->>'source'='fxembed' AND payload ? 'anchorUserId'
    )
    SELECT h.handle,h.uid,max(q.last_at) AS checked,max(h.job_id) FILTER (WHERE h.head) AS latest_head
    FROM owners h LEFT JOIN queue_job_sources q ON q.job_id=h.job_id
        AND q.source IN ('pool','mirror') AND q.last_route='replies' AND q.last_ok
    GROUP BY h.handle,h.uid
) checks ON """
COVERAGE_HISTORY = COVERAGE_CHECKS + """j.job_type='timeline' AND checks.handle=j.payload->>'handle'
     AND checks.uid=j.payload->>'anchorUserId'"""

_LISTING = "{p}.state IN ('media_only','posts_only')"
_PARTIAL = """{p}.state='partial_scan' OR {p}.reply_state='partial'
    OR ({p}.reply_state='status_only' AND {p}.reported_replies IS DISTINCT FROM 0)"""

# Project just the incomplete keys once. A join on the full progress table
# otherwise does a primary-key lookup for every historical task.
GAPS = f"""gaps AS MATERIALIZED (
    SELECT scope, ({_LISTING.format(p="sp")}) AS listing, cursor IS NULL AS ended
    FROM source_progress sp WHERE {_LISTING.format(p="sp")} OR {_PARTIAL.format(p="sp")}
)"""


def needs_coverage(progress="p", *, receipt=False):
    # An exhausted tab with a bounded cross-check is still *partial* in
    # source_progress. It is no longer an actionable repair. Keep true
    # continuation checkpoints, including historical partial_scan cursors.
    if receipt:
        # Join gaps first. Read a full job only for the handful of identities
        # that still need a suspension or remote-availability check.
        listing, ended, partial = "g.listing", "g.ended", "true"
        followup, reviewed, backlog = "h.followup", "h.reviewed", "h.independent"
        key, created = "h.job_id", "h.created_at"
        suspended = f"EXISTS (SELECT FROM jobs j WHERE j.job_id=h.job_id AND ({SUSPENDED}))"
        terminal = f"EXISTS (SELECT FROM jobs j WHERE j.job_id=h.job_id AND ({TERMINAL}))"
    else:
        listing = _LISTING.format(p=progress)
        ended = f"{progress}.cursor IS NULL"
        partial = _PARTIAL.format(p=progress)
        followup, reviewed = "j.payload ? 'coverageFollowup'", "j.payload ? 'coverageReview'"
        backlog = "coalesce(j.payload->>'backlog'='true',false)"
        key, created = "j.job_id", "j.created_at"
        suspended, terminal = SUSPENDED, TERMINAL
    return f"""NOT ({followup}) AND CASE
        WHEN {listing} THEN
            NOT ({reviewed})
            AND (checks.checked IS NULL OR checks.checked<{created}-interval '10 minutes')
            AND NOT ({backlog} AND {ended} AND coalesce(checks.latest_head>{key},false))
            AND NOT ({suspended})
        WHEN {partial} THEN NOT ({terminal})
        ELSE false END"""


def retire(db, job_id=None):
    """Under the writer lock. Keep source evidence, identifiers and cursors."""
    closed = db.execute(
        """UPDATE jobs j SET state='succeeded',lease_owner=NULL,lease_until=NULL,
              lease_token=lease_token+1,updated_at=clock_timestamp(),last_error_code=NULL,
              payload=(j.payload-'verifyMissing'-'reviewParked'-'forceNext') ||
                jsonb_strip_nulls(jsonb_build_object(
                  'retiredReason',CASE WHEN j.last_error_code='root_author_mismatch' THEN 'root_author_mismatch'
                        WHEN """ + SUSPENDED + """ THEN 'account_suspended' ELSE 'remote_post' END,
                  'retiredFrom',j.last_error_code))
           WHERE (j.state IN ('ready','dead_letter','paused') OR
                   (j.state='leased' AND (j.job_id=%s OR j.lease_until<=now())))
             AND (%s::bigint IS NULL OR j.job_id=%s)
             AND (""" + TERMINAL + """)
           RETURNING j.job_type,j.payload->>'handle' AS handle,j.payload->>'retiredReason' AS reason""",
        (job_id, job_id, job_id),
    ).fetchall()
    for row in closed:
        if row["job_type"] == "timeline" and row["reason"] == "remote_post":
            # A failed identity hint must not strand the account in syncing.
            db.execute("""UPDATE targets t SET state='ready',next_sync=now()
                       WHERE handle=%s AND source='fxembed' AND state='syncing'
                         AND NOT EXISTS (SELECT FROM jobs h WHERE h.job_type='timeline'
                             AND h.payload->>'handle'=t.handle AND h.state IN ('ready','leased')
                             AND h.payload->>'backlog' IS DISTINCT FROM 'true')""", (row["handle"],))
    return len(closed)


def stop_target(db, name, uid):
    db.execute(
        """UPDATE targets SET state='disabled' WHERE source='fxembed' AND handle=%s
              AND (user_id=%s OR user_id IS NULL)
              AND EXISTS (SELECT FROM remote_accounts WHERE handle=%s AND user_id=%s
                    AND reason='suspended' AND resolved_at IS NULL)""",
        (name, uid, name, uid),
    )

"""Release failed public pool probes during an authorized manual retry."""

from psycopg import sql

_JOB_ID = sql.SQL("j.job_id")


def retry_payload(expr, *, job_id=_JOB_ID):
    """Return a JSONB expression for a public job already checked by its caller.

    A stage bit alone can mean either success or failure. Require matching
    transport failure telemetry before clearing it. Only bare probes qualify,
    so unknown fields, pagination, waits and successful saves always survive.
    """
    return sql.SQL("""(CASE
        WHEN {p}->>'source'='fxembed' AND jsonb_typeof({p}->'pool')='object'
          AND NOT {p} ?| ARRAY['privateUid','loginRequired','requiresLogin','sourceRefused',
                               'publicReview','legacyForbiddenReview','mark','anchorPostId']
          AND NOT coalesce({p}->'publicHandoff'->'failed'='null'::jsonb,false)
        THEN coalesce((
            SELECT CASE
                WHEN q.last_route='profile' AND probe='{{"profile":true}}'::jsonb
                    THEN {p}-'pool'
                WHEN q.last_route IN ('conversation','status') AND probe='{{"status":true}}'::jsonb
                    THEN {p}-'pool'
                WHEN q.last_route=coalesce({p}->>'profileRoute','replies')
                    AND q.last_route IN ('replies','statuses','media','articles')
                    AND probe-'profile' IN ('{{"listing":true}}'::jsonb,'{{"listing":true,"paged":true}}'::jsonb)
                    THEN CASE WHEN probe ? 'profile'
                         THEN jsonb_set({p},'{{pool}}',probe-'listing'-'paged')
                         ELSE {p}-'pool' END
            END
            FROM queue_job_sources q
            CROSS JOIN LATERAL (SELECT {p}->'pool' AS probe) previous
            WHERE q.job_id={job_id} AND q.source='pool' AND NOT q.last_ok AND q.failed>0
              AND q.saved_pages=0 AND q.added=0
              AND (q.last_status IS NULL OR q.last_status IN (408,425) OR q.last_status BETWEEN 500 AND 599)
        ), {p})
        ELSE {p} END)""").format(p=expr, job_id=job_id)

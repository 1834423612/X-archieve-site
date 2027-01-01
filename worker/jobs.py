import logging
import os
import signal
import tempfile
import threading
import uuid
from concurrent.futures import Future
from contextlib import contextmanager, nullcontext
from datetime import datetime
from functools import lru_cache
from itertools import cycle
from pathlib import Path
from time import monotonic, time

import urllib3
from psycopg import OperationalError, Pipeline, sql
from psycopg.types.json import Jsonb

from . import (
    account_review,
    capture_plan,
    coverage_review,
    edge_media,
    handoff,
    job_lease,
    listing_boundary,
    media,
    media_fallback,
    mirror_progress,
    page_writes,
    pending,
    personal_imports,
    polls,
    pool_client,
    pool_progress,
    pool_transfer,
    provider_limit,
    public_recovery,
    public_sources,
    queue_metrics,
    queue_wakeup,
    reply_branches,
    reply_queue,
    retry_scope,
    route_health,
    source_admission,
    source_manager,
    source_registry,
    source_review,
    source_schedule,
    sources,
    supervisor,
)
from .database import ROOT, bound_queue_transaction, connect, migrate
from .export_budget import PackError
from .export_jobs import (
    build_export,
    reap_export_objects,
    reap_exports,
    wait_for_export,
)
from .ingest import (
    FIRST_CAPTURE,
    LOCK,
    digest,
    guard,
    ingest_page,
    queue,
    save_public_profile,
)
from .job_lease import LostLease
from .job_lease import renew as renew
from .media import (
    UpstreamError,
    collect_replica,
    download,
    media_connections,
    publish_file,
    publish_inspected,
    reap_uploads,
    variant_info,
)
from .media_queue import (
    MAX_POOL_WORKERS,
    DownloadWindow,
    lane_count,
    media_sessions,
    pool_workers,
    source_workers,
)
from .remote_state import record_failure, record_success
from .sources import (
    Conversation,
    MirrorPage,
    PartialPage,
    SourceError,
    anchored_page,
    can_try_alternative,
    fetch_page,
    public_client,
    public_profile,
    resolve_account,
    resolve_anchor,
    secondary_origin,
)
from .video_recovery import VideoValidationError, alternate_playlist, video_scope


def _lease_check(db, j, *, lock=True):
    if j["state"] != "leased":
        raise LostLease()
    return db.execute(
        """SELECT 1 FROM jobs WHERE job_id=%s AND state='leased'
           AND lease_token=%s AND lease_owner=%s AND lease_until>clock_timestamp()"""
        + (" FOR UPDATE" if lock else ""),
        (j["job_id"], j["lease_token"], j["lease_owner"]),
    )


def fence(db, j, *, lock=True):
    if not _lease_check(db, j, lock=lock).fetchone():
        raise LostLease()


# Only an explicit one-shot claim can process all work. Service lanes are
# disjoint even when downloads share the scheduler thread.
_LANES = {
    "all": sql.SQL("TRUE"),
    "archive": sql.SQL("job_type <> 'reading_export'"),
    "source": sql.SQL("job_type NOT IN ('download','reading_export')"),
    "download": sql.SQL("job_type='download'"),
    "export": sql.SQL("job_type='reading_export'"),
    "mirror": mirror_progress.CANDIDATES,
    "pool": pool_progress.CANDIDATES,
}


def claim(db, *, lane="all", allow_recovery=True, shared_claim=False, prefer_articles=False,
          pool_slots=None, share_timers=False, source_slots=None):
    if pool_slots is not None and (lane != "pool" or not 1 <= pool_slots <= MAX_POOL_WORKERS):
        raise ValueError("Invalid pool claim size")
    if source_slots is not None and (lane != "source" or not 1 <= source_slots <= source_admission.MAX_DIRECT_BATCH):
        raise ValueError("Invalid direct claim size")
    slots = pool_slots if lane == "pool" else source_slots
    jobs = _LANES[lane]
    active = sql.SQL("")
    if lane == "mirror" and not secondary_origin():
        return None
    if lane == "pool" and not pool_client.enabled():
        return [] if pool_slots is not None else None
    # Other processes may already own an author even with one local lane.
    if lane in ("pool", "mirror", "source", "archive", "all"):
        if lane in ("pool", "mirror") or shared_claim:
            # Serialize decisions about source owners with each other and
            # exclusive archive writers, without blocking unrelated R2 receipts.
            db.execute("SELECT pg_advisory_xact_lock_shared(%s)", (LOCK,))
            db.execute("SELECT pg_advisory_xact_lock(735399406)")
            # Only the scheduler promotes reply candidates. Claimants share
            # the ownership lock without scanning the backlog per free slot.
        else:
            guard(db)
        # Resolve the handful of active leases once, not once per pair of
        # candidate and active job. Use the same precedence as public_job_owner.
        active = sql.SQL("""active AS MATERIALIZED (
            SELECT job_id,job_type,lease_owner,payload,public_job_owner(payload) AS uid FROM jobs
            WHERE state='leased' AND lease_until>clock_timestamp()
              AND job_type IN ('status','timeline','window','poll_refresh')), """)
        jobs += reply_queue.owner_fence()
    # Reap and claim share the same ownership snapshot and one round trip.
    # The sets cannot overlap: exhausted vs attempts < max_attempts. Neither
    # may wait behind another worker's response commit.
    active += sql.SQL("""expired AS (
        SELECT job_id FROM jobs WHERE {} AND state='leased'
          AND lease_until<now() AND attempts>=max_attempts FOR UPDATE SKIP LOCKED),
        retired AS (
            UPDATE jobs SET state='dead_letter',lease_owner=NULL,lease_until=NULL,
                last_error_code='lease_expired' FROM expired WHERE jobs.job_id=expired.job_id
        ), """).format(jobs)
    health_join = health_rank = sql.SQL("")
    provider = sql.SQL("jobs.payload->>'source'")
    picked = returning = sql.SQL("")
    due = sql.SQL("((jobs.state='ready' AND run_after<=now()) OR (jobs.state='leased' AND lease_until<now()))")
    if lane in ("pool", "mirror"):
        history, health_join, health_rank, due, provider, extra = public_sources.alternate(lane)
        active += history
        jobs += extra
        if pool_slots is not None:
            jobs += public_sources.timer_turn(lane)
    elif lane in ("source", "archive", "all"):
        catalogue, health_join, provider, extra = public_sources.primary_plan(spread=bool(source_slots and source_slots > 1))
        jobs += extra
        if share_timers:
            jobs += public_sources.timer_turn(lane)
        if source_admission.customized():
            active += catalogue
            picked = sql.SQL(",dispatch.provider AS chosen")
            returning = sql.SQL(',c.chosen AS "_provider"')
        # Skip an entire failing list before the lease or attempts change.
        # A first page with no fixed route can still use a healthy alternative.
        health_join += sql.SQL(""" LEFT JOIN timeline_health h ON h.source={}
            AND jobs.job_type='timeline' AND jobs.payload->>'source'='fxembed'
            AND h.route=jobs.payload->>'profileRoute'
            AND (h.retry_at IS NOT NULL OR h.last_failure>now()-interval '10 minutes')
            AND h.pagination=EXISTS (SELECT FROM source_progress sp
                WHERE sp.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
                AND sp.cursor IS NOT NULL)""").format(source_admission.health_series(provider))
        # The I/O probe is fenced in route_health, but several readers can
        # win distinct jobs before the first one reaches that fence. Reserve
        # the recovering route with its real lease under the ownership lock.
        # No separate marker to clean up on rollback, restart or lease expiry.
        jobs += sql.SQL(""" AND (h.retry_at IS NULL OR (h.retry_at<=now() AND NOT EXISTS (
            SELECT FROM active a
            WHERE a.job_type='timeline' AND a.payload->>'source'='fxembed'
              AND NOT starts_with(a.lease_owner,'pool-') AND NOT starts_with(a.lease_owner,'mirror-')
              AND (CASE WHEN starts_with(a.lease_owner,'node_') THEN split_part(a.lease_owner,'/',1)
                   ELSE 'official' END)=h.source
              AND a.payload->>'profileRoute'=h.route
              AND h.pagination=EXISTS (SELECT FROM source_progress sp
                  WHERE sp.scope=coalesce(a.payload->>'scope',a.job_id::text)||':fxembed'
                    AND sp.cursor IS NOT NULL))))""")
        # A single broken cursor is a poor test of service recovery. Within
        # the same priority, interleave clean pages after failures and rotate
        # away from recent owners. A success removes the row, restoring FIFO.
        health_rank = sql.SQL("""
            CASE WHEN h.route IS NULL THEN 3 ELSE
                CASE WHEN jobs.attempts=0 THEN 0 ELSE 2 END
                + CASE WHEN h.owners && ARRAY[jobs.payload->>'handle',
                     'id:'||coalesce(jobs.payload->>'anchorUserId',jobs.payload->>'userId')]
                     THEN 1 ELSE 0 END
            END,""")
    due = public_sources.eligible(lane, due, provider)
    if lane in ("download", "all", "archive") and edge_media.configured():
        jobs += sql.SQL(""" AND (jobs.job_type<>'download' OR NOT EXISTS (
            SELECT FROM provider_cooldowns WHERE provider='cf_ingest' AND retry_at>now()))""")
    # The download predicate and sort key match jobs_download_claim_idx.
    # Source-only conditions involving now() would force a full backlog sort.
    group_rank = aging_rank = article_rank = sql.SQL("")
    if prefer_articles and lane in ("source", "archive", "pool"):
        # Apply only after all eligibility and ownership checks. Keep manual
        # work and interrupted leases ahead of background article sweeps.
        article_rank = sql.SQL("""WHEN jobs.job_type='timeline'
              AND jobs.payload->>'source'='fxembed' AND jobs.payload->>'profileRoute'='articles'
              THEN least(priority,98)""")
    if lane == "download":
        jobs += sql.SQL(" AND jobs.state IN ('ready','leased')")
        if not allow_recovery:
            jobs += sql.SQL(" AND jobs.last_error_code IS DISTINCT FROM 'edge_resource_limit'")
    else:
        group_rank = sql.SQL("""CASE WHEN job_type IN ('timeline','status') AND priority={} THEN -1
            WHEN job_type IN ('download','gc') THEN 0 ELSE 1 END,""").format(sql.Literal(FIRST_CAPTURE))
        aging_rank = sql.SQL("""WHEN jobs.job_type='status' AND jobs.payload ?| ARRAY['replyQueue','replyRechecks']
              AND jobs.run_after<=now()-interval '5 minutes' THEN least(priority,99)
            WHEN jobs.job_type='timeline' AND priority>100 AND jobs.payload ? 'recoveryRoute'
              AND greatest(jobs.updated_at,jobs.run_after)<=now()-interval '5 minutes' THEN 99""")
    if lane == "pool":
        # Serve delayed second pages before a busy sync queue outlives the
        # 90s handoff window. New heads and explicit retries still win.
        aging_rank += sql.SQL("""
            WHEN jobs.job_type='status' AND jobs.payload->'pool' ? 'next'
            AND jobs.run_after<=now()-interval '30 seconds' THEN least(priority,99)
            WHEN jobs.job_type='timeline' AND jobs.payload->'recent'='true'::jsonb
            AND jobs.payload->'pool' ? 'next' AND jobs.payload->'pool'->>'pages'='1'
            AND NOT jobs.payload ?| ARRAY['backlog','profileRoute']
            AND jobs.updated_at<=now()-interval '30 seconds' THEN least(priority,99)""")
    if lane in ("pool", "mirror", "source", "archive", "all"):
        health_rank = reply_queue.OWNER_RANK + health_rank
    # Keep the partial-index predicate outside route-dependent ORs. If
    # an early handoff references a joined reader, PostgreSQL cannot push
    # the state test down through the join and can route the entire archive.
    eligible = sql.SQL("FROM jobs {} WHERE jobs.state IN ('ready','leased') AND {} AND attempts<max_attempts AND {}").format(
        health_join, jobs, due
    )
    order = sql.SQL("""{}
          CASE
            WHEN jobs.payload->>'forceNext'='single' THEN least(priority,70)
            WHEN jobs.payload->>'forceNext'='batch' THEN least(priority,80)
            -- Admission above still requires an expired lease and an eligible
            -- source. Resume interrupted work ahead of ordinary sync traffic.
            WHEN jobs.state='leased' THEN least(priority,85)
            WHEN jobs.last_error_code='source_check' THEN least(priority,90)
            {}
            -- A steady stream of account syncs must not starve the bounded
            -- comment queue or a side listing. Only age due work, never relax admission gates.
            {}
            ELSE priority END,{} run_after,job_id""").format(group_rank, article_rank, aging_rank, health_rank)
    owner = sql.SQL("%s")
    if slots and slots > 1:
        candidate = source_admission.batch_candidates(eligible, order, slots, pool=lane == "pool", picked=picked)
        owner = sql.SQL("%s || '-' || j.job_id::text")
    else:
        candidate = sql.SQL("""candidate AS (
            SELECT jobs.job_id{} {} ORDER BY {} FOR UPDATE OF jobs SKIP LOCKED LIMIT 1)""").format(picked, eligible, order)
    result = db.execute(
        sql.SQL("""WITH {}{}
        UPDATE jobs j SET state='leased',lease_token=lease_token+1,lease_until=clock_timestamp()+{duration},
          payload=CASE WHEN j.payload ?| ARRAY['forceNext','timerTurn'] THEN j.payload-'forceNext'-'timerTurn' ELSE j.payload END,
          lease_owner={},attempts=attempts+CASE WHEN %s AND j.job_type='timeline' THEN 0 ELSE 1 END,updated_at=now()
        FROM candidate c WHERE j.job_id=c.job_id RETURNING j.*{}, {page} AS "_pageLease"
        """).format(
            active, candidate, source_admission.lease_owner(owner) if picked != sql.SQL("") else owner, returning,
            duration=job_lease.DURATION, page=job_lease.PUBLIC,
        ),
        ((lane + "-" if lane in ("mirror", "pool") else "") + uuid.uuid4().hex, lane in ("mirror", "pool")),
    )
    selected = result.fetchall() if slots is not None else result.fetchone()
    if lane == "pool" and not selected and source_registry.source("pool").permits("conversation"):
        expansion = reply_branches.claim(db)
        if expansion:
            return [expansion] if pool_slots is not None else expansion
    return selected


@contextmanager
def heartbeat(job):
    stop = threading.Event()
    lane = threading.current_thread()

    def keep_alive():
        while not stop.wait(60):
            try:
                with connect() as conn:
                    if not renew(conn, job):
                        return
                if isinstance(lane, supervisor.Lane) and job["job_type"] in ("download", "reading_export"):
                    lane.progress()
            except Exception:
                # A transient disconnect can recover on the next beat. Final
                # attachment still checks the token and lease in PostgreSQL.
                continue

    thread = threading.Thread(target=keep_alive, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()


def release(db, j, state, delay=0, error=None, reset=False, *, partial=False, update_target=True, keep_first=False):
    check_reply = error == "reply_scope_changed" and j["payload"].get("replyQueue")
    if check_reply:
        guard(db)
    fence(db, j)
    if "publicReview" in j["payload"] and (not error or error == "page_budget"):
        db.execute("UPDATE jobs SET payload=payload-'publicReview' WHERE job_id=%s", (j["job_id"],))
        j["payload"].pop("publicReview", None)
    # A failed read is not a saved page. Keep the boost for a compatible
    # reader taking over the first capture, even after an explicit wait.
    saved_page = not keep_first and (not error or error == "page_budget")
    db.execute(
        """UPDATE jobs SET state=%s,lease_owner=NULL,lease_until=NULL,run_after=now()+make_interval(secs=>%s),
                  priority=CASE WHEN priority=%s AND %s AND job_type IN ('status','timeline') THEN 100 ELSE priority END,
                  attempts=CASE WHEN %s THEN 0 ELSE attempts END,last_error_code=%s,updated_at=now()
                  WHERE job_id=%s""",
        (state, delay, FIRST_CAPTURE, saved_page, reset, error, j["job_id"]),
    )
    if check_reply:
        public_recovery.finish_unavailable_replies(db, j["job_id"])
    if state in ("paused", "dead_letter") and j["job_type"] in ("status", "timeline"):
        pending.retire(db, j["job_id"])
    payload = j["payload"]
    handle = payload.get("handle")
    if (update_target and handle and j["job_type"] == "timeline" and state == "succeeded"
            and not partial and payload.get("source") == "fxembed" and payload.get("listedStatuses")
            and payload.get("backlog") and not payload.get("recoveryRoute")
            and payload.get("headRoute") in ("replies", "statuses") and payload.get("anchorUserId")):
        # A detached first scan can be the only run the owner requested.
        # Report completion only for the latest full head. Never re-arm the
        # timer, overwrite a pause, or mark a side listing as a full sync.
        db.execute(
            """UPDATE targets t SET last_success=now()
               WHERE t.handle=%s AND t.user_id=%s AND t.source='fxembed'
                 AND t.state='waiting' AND t.capture_policy->>'scheduled'='false'
                 AND (%s='replies' OR t.capture_policy->'reply'='false'::jsonb)
                 AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_id>%s AND n.job_type='timeline'
                       AND n.payload->>'source'=t.source AND n.payload->>'handle'=t.handle
                       AND NOT n.payload ?| ARRAY['recoveryRoute','mark','privateUid']
                       AND NOT starts_with(n.dedupe_key,'enrich:'))""",
            (handle, payload["anchorUserId"], payload["headRoute"], j["job_id"]),
        )
    if update_target and handle and j["job_type"] == "timeline" and not payload.get("backlog"):
        target_state = {"ready": "syncing", "succeeded": "waiting"}.get(state, state)
        db.execute(
            """UPDATE targets SET state=%s,last_success=CASE WHEN %s THEN now() ELSE last_success END,
                      next_sync=CASE WHEN %s THEN now()+make_interval(secs=>%s) ELSE next_sync END
               WHERE handle=%s AND (state IS DISTINCT FROM %s OR %s)""",
            (
                target_state,
                state == "succeeded" and not partial,
                state == "succeeded",
                max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))),
                handle,
                target_state,
                state == "succeeded",
            ),
        )


def recover_scheduled_jobs(db):
    """Run bounded repairs under the scheduler fence, outside the hot claim path."""
    pending.retire(db)
    account_review.schedule_rechecks(db)
    source_review.resume_missing_profiles(db)
    retry_scope.stop_replayed_history(db)
    if pool_client.enabled():
        retry_scope.recover_unread(db, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600")))
    if reply_queue.limit():
        public_recovery.resume_missing_reply(db)
    # Reuse the same lease history, scope, cursor and provider. Only extend the
    # default five attempts once, including jobs stranded by earlier workers.
    # A 429 always passes through the provider cooldown before it can be claimed.
    # Don't revive an obsolete request after an account change or a manual pause.
    # Older workers paused an entire target on a stalled cursor or a generic
    # provider parse error. Retry just its latest foreground checkpoint once.
    db.execute("""
        WITH interrupted_heads AS (
            -- Older readers conflated a skipped head and a missing media
            -- listing with malformed responses. Keep the official deadline
            -- and attempt count. Ordinary admission still fences each reader.
            UPDATE jobs j SET last_error_code='route_cooling'
            FROM queue_job_sources q
            WHERE j.job_type='timeline' AND j.state='ready' AND j.last_error_code='invalid_response'
              AND j.priority=%s AND j.payload->>'source'='fxembed' AND j.run_after>now() AND j.attempts>0
              AND NOT j.payload ?| ARRAY['profileRoute','backlog','privateUid','mark','loginRequired',
                  'requiresLogin','anchorPostId','pool','publicHandoff','publicReview','sourceRefused']
              AND q.job_id=j.job_id AND q.source='official' AND q.last_status=404 AND NOT q.last_ok
              AND q.last_route='media' AND q.saved_pages=0 AND q.limited=0
              AND q.last_at>=j.updated_at-interval '1 minute'
              AND EXISTS (SELECT FROM timeline_health h WHERE h.source='official' AND NOT h.pagination
                  AND h.route IN ('replies','statuses') AND q.last_at BETWEEN h.last_failure AND h.retry_at)
        ), recovered AS (
            UPDATE jobs j SET state='ready', updated_at=now(),
                max_attempts=CASE WHEN j.max_attempts=5 AND j.attempts=5 THEN 12 ELSE j.max_attempts END,
                run_after=CASE WHEN j.last_error_code='http_429' THEN j.run_after
                    ELSE greatest(j.run_after, greatest(now(),
                     CASE WHEN j.attempts>=5 THEN j.updated_at+interval '15 min' END)
                     + make_interval(secs=>mod(j.job_id,60))) END
            WHERE j.job_type IN ('timeline','status') AND j.payload->>'source'='fxembed'
              AND j.state IN ('paused','dead_letter') AND j.attempts>0
              AND NOT j.payload ?| ARRAY['unreadExhausted','checkpointExhausted']
              AND ((j.max_attempts=5 AND j.attempts=5 AND (
                    j.last_error_code ~ '^http_5[0-9]{2}$' OR j.last_error_code IN (
                    'http_408','http_429','invalid_response','route_cooling','missing_replies','URLError',
                    'TimeoutError','ConnectionError','ConnectionResetError','NewConnectionError',
                    'NameResolutionError','ConnectTimeoutError','ReadTimeoutError','ProtocolError')))
                OR (j.last_error_code='http_429' AND j.attempts<j.max_attempts))
              AND NOT EXISTS (SELECT FROM exclusions e
                              WHERE e.post_id IN (j.payload->>'id',j.payload->>'anchorPostId'))
              AND CASE WHEN j.job_type='status' THEN
                   NOT public_post_locked(j.payload->>'id',public_job_owner(j.payload))
                   AND NOT EXISTS (
                   SELECT FROM jobs n WHERE n.job_type='status' AND n.job_id>j.job_id
                       AND n.payload->>'id'=j.payload->>'id')
              ELSE EXISTS (
                   SELECT FROM targets t WHERE t.handle=j.payload->>'handle' AND t.source='fxembed'
                       AND coalesce(j.payload->>'anchorUserId',j.payload->>'userId',t.user_id)
                           IS NOT DISTINCT FROM t.user_id
                       AND CASE WHEN j.payload->>'backlog'='true'
                           THEN t.state IN ('syncing','waiting','ready')
                           ELSE t.state IN ('paused','dead_letter') AND NOT EXISTS (
                               SELECT FROM jobs n WHERE n.job_type='timeline' AND n.job_id>j.job_id
                                   AND n.payload->>'handle'=t.handle
                                   AND n.payload->>'backlog' IS DISTINCT FROM 'true') END
              ) END
            RETURNING j.job_type,j.payload
        ), resumed AS (
            UPDATE jobs j SET state='ready', attempts=0, updated_at=now(),
                payload=j.payload || '{"resumedCheckpoint":true}'::jsonb
            FROM targets t
            WHERE t.source='fxembed' AND t.state='paused'
              AND j.job_id=(
                  SELECT job_id FROM jobs WHERE job_type='timeline'
                  AND payload->>'handle'=t.handle AND payload->>'source'='fxembed'
                  AND payload->>'backlog' IS DISTINCT FROM 'true'
                  ORDER BY job_id DESC LIMIT 1)
              AND j.state='paused' AND j.run_after<=now()
              AND j.last_error_code IN ('repeated_cursor','page_budget','SourceError')
              AND NOT j.payload ? 'resumedCheckpoint'
            RETURNING t.handle
        )
        UPDATE targets SET state='syncing' WHERE handle IN (
            SELECT handle FROM resumed UNION ALL
            SELECT payload->>'handle' FROM recovered
            WHERE job_type='timeline' AND payload->>'backlog' IS DISTINCT FROM 'true')
    """, (FIRST_CAPTURE,))


def schedule(db, *, maintenance=True, timers=None):
    guard(db)
    if maintenance:
        recover_scheduled_jobs(db)
    # Older workers detached even a failed first page. Let its retry budget
    # finish before launching another scheduled head for the same account.
    planned = []
    for target in db.execute(sql.SQL("""
        WITH due AS MATERIALIZED (
        SELECT * FROM targets t WHERE t.state IN ('ready','waiting') AND t.next_sync<=now()
        -- A manual sync explicitly sets ready. Only the timer consumes
        -- waiting targets. Cursors and the rest of this run stay eligible.
        AND (t.state='ready' OR t.capture_policy->>'scheduled' IS DISTINCT FROM 'false')
        AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.user_id=t.user_id
                        AND a.reason='suspended' AND a.resolved_at IS NULL)
        AND NOT EXISTS (
            SELECT FROM jobs j JOIN source_progress s
              ON s.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
            WHERE t.state='waiting' AND t.source='fxembed' AND j.job_type='timeline'
              AND j.state IN ('ready','leased') AND j.payload->>'source'=t.source
              AND j.payload->>'handle'=t.handle AND j.payload->>'backlog'='true'
              AND coalesce(j.payload->>'anchorUserId',j.payload->>'userId')=t.user_id
              AND NOT j.payload ? 'recoveryRoute' AND s.pages=0 AND s.cursor IS NULL)
        ORDER BY t.next_sync,t.handle
        LIMIT 32 FOR UPDATE OF t SKIP LOCKED
        )
        SELECT due.*, prior.route AS previous_route, prior.heads AS listing_heads,
               sp.state AS previous_coverage,
               CASE WHEN sp.target=due.handle AND sp.provider='fxembed' AND sp.mode='timeline'
                         AND sp.endpoint='fxembed-v2-profile-'||prior.route
                   THEN prior.complete_peer END AS complete_peer,
               {cold} AS head_cooling
        FROM due
        LEFT JOIN LATERAL (
            SELECT payload->>'headRoute' AS route, payload->'listingHeads' AS heads,
                   CASE WHEN state='succeeded' AND parent_job_id IS NULL AND dedupe_key=payload->>'scope'
                             AND NOT payload ?| ARRAY['privateUid','backlog','byHandle','coverageFollowup']
                             AND payload->>'userId'=due.user_id AND payload->'pool'->>'uid'=due.user_id
                             AND payload->'pool' @> '{{"paged":true,"listing":true,"outcome":"end"}}'::jsonb
                             AND payload->'pool'->>'route' IN ('statuses','replies')
                             AND payload->'pool'->>'pages' IN ('2','3')
                             AND payload->'pool'->>'terminalHead' ~ '^[0-9a-f]{{64}}$'
                        THEN jsonb_build_object(payload->'pool'->>'route',payload->'pool'->>'terminalHead')
                   END AS complete_peer,
                   coalesce(payload->>'scope',job_id::text)||':fxembed' AS scope
            FROM jobs
            WHERE due.source='fxembed' AND due.user_id IS NOT NULL
              AND job_type='timeline' AND payload->>'source'=due.source
              AND payload ? 'headRoute' AND NOT payload ? 'recoveryRoute'
              AND (state='succeeded' OR payload->>'backlog'='true')
              AND payload->>'handle'=due.handle AND payload->>'anchorUserId'=due.user_id
            ORDER BY job_id DESC LIMIT 1
        ) prior ON true
        LEFT JOIN source_progress sp ON sp.scope=prior.scope
        ORDER BY due.next_sync,due.handle
    """).format(cold=source_admission.direct_blocked(source_admission.initial_listing_sql("due")))).fetchall():
        run = uuid.uuid4().hex
        p = {
            "handle": target["handle"],
            "source": target["source"],
            "scope": run,
            "recent": bool(target["head_ids"]),
            "anchors": target["head_ids"],
            "userId": target["user_id"],
        }
        if target["source"] == "fxembed" and target["user_id"]:
            if target["last_success"] and target["state"] == "waiting":
                p["refreshProfile"] = True
            prior = target["previous_route"]
            if prior:
                p.update(anchorUserId=target["user_id"], headRoute=prior)
                if target["head_ids"]:
                    # A legacy job has a single route. Never seed a different
                    # route from it or revive a map after a manual reset.
                    heads = target["listing_heads"]
                    if heads is None:
                        heads = {prior: target["head_ids"]}
                    p["listingHeads"] = heads
                    p["anchors"] = heads.get(prior, [])
                    p["recent"] = bool(p["anchors"])
                if target["previous_coverage"] in ("media_only", "posts_only"):
                    # Start on the richest available route, keeping the
                    # fallback's anchors for its next independent head.
                    p["coverageCheck"] = target["previous_coverage"]
                    # The same indexed lookup supplies a full-page digest.
                    # No earlier ticket, request body or extra query.
                    if p.get("refreshProfile") and target.get("complete_peer"):
                        p["priorTerminal"] = target["complete_peer"]
        if target["source"] == "fxembed" and target["user_id"] and capture_plan.article_only(target["capture_policy"]):
            _article_head(p, target["user_id"])
        if timers is not None and target["source"] == "fxembed":
            route = "profile" if not target["user_id"] else capture_plan.initial_listing(target["capture_policy"])
            turn = queue_wakeup.timer_turn(route, target["head_cooling"] and route != "profile")
            if turn:
                p["timerTurn"] = turn
            timers.append(run)
        planned.append(p)
    if planned:
        # The ordered, locked targets above stay locked through this write.
        # Only owners whose timer was actually enqueued may enter syncing.
        db.execute("""
            WITH enqueued AS (
                INSERT INTO jobs(job_type, dedupe_key, payload)
                SELECT 'timeline', item->>'scope', item
                FROM jsonb_array_elements(%s::jsonb) WITH ORDINALITY AS batch(item, pos)
                ORDER BY pos
                ON CONFLICT (job_type, dedupe_key) DO NOTHING
                RETURNING payload->>'handle' AS handle
            )
            UPDATE targets t SET state='syncing' FROM enqueued e WHERE t.handle=e.handle
        """, (Jsonb(planned),))
    if maintenance:
        schedule_healthy_media(db)
        reply_branches.expire(db)
        public_recovery.release_stalled_heads(db, max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))))
        public_recovery.resume_posts_only(db)
        public_recovery.resume_checkpoints(db)
        public_recovery.reconcile_failed_listings(db)
        public_recovery.resume_legacy_listings(db)
    return reply_queue.dispatch(db)


def schedule_healthy_media(db):
    """Fill one gap during a local outage, even before a blocked page gets a lease."""
    if not public_sources.can_finish_listing("media"):
        return
    # Only a verified, active main timeline can initiate a separate media scan.
    # Leave every cursor on its own list, and never race an existing scan.
    db.execute(sql.SQL("""
        WITH candidate AS (
            SELECT j.job_id, t.handle, t.user_id, j.dedupe_key||':sweep:media' AS scope
              FROM jobs j
              JOIN targets t ON t.handle=j.payload->>'handle' AND t.user_id=j.payload->>'anchorUserId'
              JOIN timeline_health h ON h.source={series} AND h.retry_at>now()
                AND h.route=j.payload->>'profileRoute' AND h.pagination
              JOIN source_progress p ON p.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
                AND p.cursor IS NOT NULL
             WHERE j.job_type='timeline' AND j.state='ready' AND j.run_after<=now()
               AND j.payload->>'source'='fxembed' AND t.source='fxembed' AND t.state='syncing'
               AND h.route IN ('replies','statuses') AND j.attempts<j.max_attempts
               AND NOT j.payload ?| ARRAY['recoveryRoute','sweepsQueued','backlog','mediaSweepQueued',
                  'privateUid','loginRequired','requiresLogin','publicReview','reviewParked','sourceRefused']
               AND public_hold_until(j.payload) IS NULL
               AND coalesce(j.payload->>'userId',t.user_id)=t.user_id
               AND coalesce(j.payload->>'checkpointOwner',t.user_id)=t.user_id
               AND NOT ({media_blocked})
               AND NOT EXISTS (SELECT FROM protected_authors WHERE user_id=t.user_id OR handle=t.handle)
               AND NOT EXISTS (SELECT FROM remote_accounts WHERE resolved_at IS NULL
                               AND (user_id=t.user_id OR handle=t.handle))
               -- Exclude one set of non-null owner IDs across all candidates.
               -- A correlated anti-join rescans historical payloads for each
               -- blocked author while holding the writer lock. Prune by
               -- state and age before reading the JSON in those rows.
               AND t.user_id NOT IN (
                   WITH live AS MATERIALIZED (
                       SELECT payload FROM jobs
                       WHERE job_type='timeline' AND (state IN ('ready','leased')
                           OR last_error_code='manual_pause' OR updated_at>now()-interval '6 hours')
                   )
                   SELECT coalesce(payload->>'anchorUserId',payload->>'userId')
                   FROM live
                   WHERE payload->>'source'='fxembed' AND payload->>'profileRoute'='media'
                     AND coalesce(payload->>'anchorUserId',payload->>'userId') IS NOT NULL)
             ORDER BY j.run_after, j.job_id LIMIT 1 FOR UPDATE OF j SKIP LOCKED
        ), queued AS (
            INSERT INTO jobs(job_type,dedupe_key,payload,priority,parent_job_id)
            SELECT 'timeline',scope,jsonb_build_object(
                'handle',handle,'source','fxembed','scope',scope,'anchorUserId',user_id,
                'backlog',true,'profileRoute','media','recoveryRoute','media'
            ),120,job_id FROM candidate ON CONFLICT(job_type,dedupe_key) DO NOTHING
            RETURNING parent_job_id
        )
        UPDATE jobs j SET payload=j.payload||'{{"mediaSweepQueued":true}}'::jsonb
        FROM queued WHERE j.job_id=queued.parent_job_id
    """).format(series=source_admission.issuer_key("j", series=True),
                media_blocked=source_admission.direct_blocked(sql.Literal("media"), any_phase=True)))


def _article_head(payload, uid):
    # A selected article head owns its timer but no ordinary-post coverage.
    anchors = (payload.get("listingHeads") or {}).get("articles", [])
    payload.update(profileRoute="articles", headRoute="articles", articleHead=True,
                   anchorUserId=uid, anchors=anchors, recent=bool(anchors))
    payload.pop("coverageCheck", None)


def _skip_disabled(db, job, policy):
    route = job["payload"].get("profileRoute")
    if (not route or job["payload"].get("source") != "fxembed"
            or capture_plan.listing_allowed(policy, route)):
        return False
    guard(db)
    fence(db, job)
    db.execute("""UPDATE jobs SET payload=payload||'{"retiredReason":"capture_scope_changed"}'::jsonb
                  WHERE job_id=%s""", (job["job_id"],))
    release(db, job, "succeeded", update_target=False)
    if not job["payload"].get("backlog"):
        db.execute("""UPDATE targets SET state='ready',next_sync=now()
                      WHERE handle=%s AND state='syncing'""", (job["payload"]["handle"],))
    return True


def schedule_sweeps(db, job, payload, *, articles_only=False):
    """Independently page the public listings that can fill gaps in this route."""
    if not payload.get("anchorUserId") or payload.get("recoveryRoute") or payload.get("sweepsQueued"):
        return
    alternatives = (
        ("articles",)
        if articles_only
        else {
            "replies": ("statuses", "media"),
            "statuses": ("media",),
            "media": () if payload.get("listedStatuses") else ("statuses", "articles"),
        }.get(payload.get("profileRoute"))
    )
    if not alternatives:
        return
    # Resolve all alternatives and the live policy in one round trip. The
    # partial open-collection and recent-history indexes cover different sets.
    # A single OR over both makes even an empty check visit every timeline.
    uid = payload["anchorUserId"]
    check = db.execute(
        """SELECT (SELECT capture_policy FROM targets WHERE handle=%s) AS policy,
                  ARRAY(
                    SELECT coalesce(payload->>'recoveryRoute',payload->>'profileRoute')
                    FROM jobs WHERE job_type='timeline' AND state<>'succeeded'
                      AND (state IN ('ready','leased') OR last_error_code='manual_pause')
                      AND payload->>'source'='fxembed' AND payload->>'anchorUserId'=%s
                    UNION ALL
                    SELECT coalesce(payload->>'recoveryRoute',payload->>'profileRoute')
                    FROM jobs WHERE job_type='timeline' AND updated_at>now()-interval '6 hours'
                      AND payload ? 'recoveryRoute'
                      AND payload->>'source'='fxembed' AND payload->>'anchorUserId'=%s
                  ) AS covered""",
        (payload["handle"], uid, uid),
    ).fetchone()
    for alternative in alternatives:
        if alternative in check["covered"] or not public_sources.can_finish_listing(alternative):
            continue
        if check["policy"] is not None and not capture_plan.listing_allowed(check["policy"], alternative):
            continue
        scope = f"{payload.get('scope', job['job_id'])}:sweep:{alternative}"
        queue(
            db,
            "timeline",
            scope,
            {
                "handle": payload["handle"],
                "source": "fxembed",
                "scope": scope,
                "anchorUserId": payload["anchorUserId"],
                "backlog": True,
                "profileRoute": alternative,
                "recoveryRoute": alternative,
            },
            priority=140 if alternative == "articles" else 100,
        )
    payload["sweepsQueued"] = True
    db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(payload), job["job_id"]))


def _pending_history(db, job, payload, uid, route, cursor):
    """Only the same account and lookup route can share an opaque continuation."""
    return db.execute(
        """SELECT FROM jobs j JOIN source_progress s
           ON s.scope=coalesce(j.payload->>'scope',j.job_id::text)||':fxembed'
           WHERE j.job_id<%s AND j.job_type='timeline' AND j.state<>'succeeded'
             AND j.payload->>'source'='fxembed' AND j.payload->>'backlog'='true'
             AND coalesce(j.payload->>'anchorUserId',j.payload->>'userId')=%s
             AND j.payload->>'profileRoute'=%s AND s.cursor=%s
             AND j.payload->>'readerIssuer' IS NOT DISTINCT FROM %s
             AND coalesce(j.payload->>'byHandle','false')=%s
             AND (j.payload->>'byHandle' IS DISTINCT FROM 'true' OR j.payload->>'handle'=%s)
           LIMIT 1""",
        (
            job["job_id"],
            uid,
            route,
            cursor,
            source_manager.primary().issuer if source_manager.primary().peer else None,
            "true" if payload.get("byHandle") else "false",
            payload["handle"],
        ),
    )


def defer_history(db, job, payload, error, *, retry, delay=300, reset=True):
    """Release the account for head scans without declaring history complete."""
    release(
        db,
        job,
        "ready" if retry else "paused",
        delay=delay,
        error=error,
        reset=retry and reset,
    )
    if not payload.get("backlog"):
        db.execute(
            "UPDATE jobs SET payload=%s WHERE job_id=%s",
            (Jsonb({**payload, "backlog": True}), job["job_id"]),
        )
        db.execute(
            """UPDATE targets SET state='waiting',next_sync=now()+make_interval(secs=>%s)
               WHERE handle=%s AND state<>'disabled'""",
            (
                max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600")), delay if not retry else 0),
                payload["handle"],
            ),
        )


def _progress_exclusions(db, items):
    return db.execute(
        "SELECT post_id FROM exclusions WHERE post_id=ANY(%s)",
        ([item["id"] for item in items if not item.get("_context")],),
    )


def _observed_dates(items, excluded, previous=()):
    times = [datetime.fromisoformat(value) for value in previous]
    for item in items:
        if item.get("_context") or item["id"] in excluded:
            continue
        stamp = item.get("eventAt") or (item.get("createdAt") if item.get("kind") != "repost" else None)
        if stamp:
            times.append(datetime.fromisoformat(stamp))
    return [min(times).isoformat(), max(times).isoformat()] if times else []


def record_progress(db, scope, payload, mode, items, cursor, seen, state, pages, *, removed=None, observed=None):
    if observed is None:
        if removed is None:
            removed = _progress_exclusions(db, items)
        observed = _observed_dates(items, {r["post_id"] for r in removed})
    start, end = payload.get("window") or (None, None)
    db.execute(
        """INSERT INTO source_progress(scope,cursor,seen,state,pages,provider,target,mode,
               requested_from,requested_until,observed_from,observed_until)
           VALUES (%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s),%s,%s)
           ON CONFLICT(scope) DO UPDATE SET cursor=excluded.cursor,seen=excluded.seen,state=excluded.state,
               pages=excluded.pages,provider=excluded.provider,target=excluded.target,mode=excluded.mode,
               requested_from=excluded.requested_from,requested_until=excluded.requested_until,
               observed_from=least(source_progress.observed_from,excluded.observed_from),
               observed_until=greatest(source_progress.observed_until,excluded.observed_until),updated_at=now()""",
        (
            scope,
            cursor,
            seen,
            state,
            pages,
            payload["source"],
            payload.get("handle") or payload.get("id"),
            mode,
            start,
            end,
            *(observed or (None, None)),
        ),
    )


def capture_replies(
    db, scope, target, conversation, progress, items, cursor, *, profile_ids,
    incomplete=False, traversed=None, job_id=None, branch_depth=0,
):
    """Keep distinct reply IDs across pages and count only records retained locally."""
    previous = set(progress.get("reply_ids") or [])
    direct = set(progress.get("direct_reply_ids") or [])
    excluded = {
        r["post_id"]
        for r in db.execute(
            "SELECT post_id FROM exclusions WHERE post_id=ANY(%s)",
            (list(conversation.replies),),
        )
    } if conversation.replies else set()
    new = conversation.replies.keys() - previous - excluded
    direct.update(pid for pid in new if conversation.replies[pid] == target)
    archived = previous | new
    # Lifetime IDs deduplicate writes, but on a revisit a page full of saved
    # replies can still advance this ranking toward an unseen older reply.
    advancing = bool(new)
    if traversed is not None:
        page_ids = new | (conversation.revisited & previous)
        advancing = bool(page_ids - traversed)
        traversed.update(page_ids)
    # FxEmbed can return empty pages with an endless series of fresh cursors.
    repeated = bool(cursor and cursor in (progress.get("seen") or []))
    if not incomplete and (repeated or (progress.get("cursor") and not advancing)):
        cursor = None
    # Keep the first observation of each reply. A pool head may have handed
    # back an incomplete focal post for a fresh, cursor-free public request.
    seen = previous | ({target} if progress.get("endpoint") else set())
    if target in seen and not progress.get("cursor"):
        root = next((item for item in items if item["id"] == target and not item.get("_context")), None)
        if root and root.get("complete", True) and db.execute(
            """SELECT FROM posts p LEFT JOIN post_versions v ON v.version_id=p.selected_version_id
               WHERE p.post_id=%s AND p.author_user_id=%s
                 AND (v.is_text_complete IS NOT TRUE OR jsonb_array_length(v.raw_post->'media')<%s)""",
            (target, (root.get("author") or {}).get("id"), len(root.get("media") or [])),
        ).fetchone() is not None:
            seen.discard(target)
    unique = []
    for item in items:
        if item["id"] not in seen:
            unique.append(item)
            seen.add(item["id"])
    # Notices carry no author, text or media. Never count them as a saved
    # reply or let one prevent an actual reply being archived on a later pass.
    for notice in conversation.unavailable:
        if notice["id"] not in seen:
            unique.append(notice)
            seen.add(notice["id"])
    ingest_page(
        db, {"posts": unique}, "fxembed", endpoint=conversation.endpoint, profile_ids=profile_ids
    )
    # An overlapping page can add an upstream label to a previously
    # archived edge even when all of its contents have been deduplicated.
    reply_branches.label(db, conversation.labels, archived)
    if job_id and (not branch_depth or new):
        reply_branches.enqueue(db, job_id, scope, target, conversation, branch_depth + 1)
    conversation.saved_count = len(new)
    if branch_depth:
        if new:
            db.execute(
                """UPDATE source_progress SET reply_ids=%s,direct_reply_ids=%s,updated_at=now()
                   WHERE scope=%s""",
                (sorted(archived), sorted(direct), scope),
            )
        return None
    reported = progress.get("reported_replies")
    if reported is None:
        reported = conversation.reported
    if conversation.pool_supplement or cursor or incomplete:
        state = "partial"
    elif repeated or conversation.unavailable or (reported is not None and len(direct) < reported):
        # A public reply counter does not promise a readable post per unit.
        # Preserve the count and IDs, without manufacturing more work.
        state = "visible_only"
    elif not conversation.has_replies:
        state = "status_only" if reported == 0 else "visible_only"
    else:
        state = "endpoint_exhausted"
    db.execute(
        """UPDATE source_progress SET endpoint=%s,reply_state=%s,reported_replies=%s,
           reply_ids=%s,direct_reply_ids=%s WHERE scope=%s""",
        (
            conversation.endpoint,
            state,
            reported,
            sorted(archived),
            sorted(direct),
            scope,
        ),
    )
    return cursor


def mark_reply_context(items, uid):
    """The flat with_replies feed can include ancestors by other authors."""
    rows = [item for item in items if not item.get("_context")]
    by_id = {item["id"]: item for item in rows}
    parents = [
        (item["replyTo"], item.get("kind", "reply"))
        for item in rows
        if (item.get("owner") or item["author"])["id"] == uid and item.get("replyTo")
    ]
    related = {}
    while parents:
        pid, kind = parents.pop()
        if pid not in by_id or kind in related.setdefault(pid, set()):
            continue
        related[pid].add(kind)
        if parent := by_id[pid].get("replyTo"):
            parents.append((parent, kind))
    for item in rows:
        if item["id"] in related and not item.get("owner") and item["author"]["id"] != uid:
            item["_context"] = True
            # A flat ancestor can precede its reply or follow an unrelated
            # event. Keep the switches of its actual children, not its neighbor.
            item["_contextKinds"] = sorted(related[item["id"]])


def owned_timeline(items, uid, *, with_replies):
    # Each top-level event is followed by its own quoted context. Filter groups
    # before ingestion so unrelated authors cannot create profiles or downloads.
    groups = []
    for item in items:
        if not item.get("_context"):
            groups.append([])
        if groups:
            groups[-1].append(item)
    if items and not any((g[0].get("owner") or g[0]["author"])["id"] == uid for g in groups):
        raise SourceError("Unexpected timeline owner", "timeline_owner_mismatch")
    if with_replies:
        mark_reply_context(items, uid)
    return [
        item
        for g in groups
        if g[0].get("_context") or (g[0].get("owner") or g[0]["author"])["id"] == uid
        for item in g
    ]


def checkpoint_identity(db, j, payload):
    # Only the standalone worker opts into committing before the next network
    # operation. Callers which manage their own transaction retain full rollback.
    db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(payload), j["job_id"]))
    db.commit()
    page_writes.release(db)
    bound_queue_transaction(db)
    j["payload"] = payload.copy()


def _terminal_check(db, j):
    return db.execute(
        "SELECT 1 FROM jobs j WHERE j.job_id=%s AND (" + pending.TERMINAL + ")",
        (j["job_id"],),
    )


def _listing_records(db, uid, items):
    ids = list(dict.fromkeys(item["id"] for item in items))
    if not ids:
        return ()
    reposts = [i["id"] for i in items if i.get("kind") == "repost" and not i.get("_context")]
    return db.execute(
        """SELECT post_id,false AS removed,CASE WHEN post_id=ANY(%s)
                 AND NOT EXISTS(SELECT FROM timeline_events e WHERE e.displayed_post_id=p.post_id
                     AND e.owner_user_id=%s AND e.event_kind='repost')
                 THEN author_user_id END AS unlinked_author
           FROM posts p WHERE post_id=ANY(%s) AND NOT is_stub
           UNION ALL SELECT post_id,true,NULL FROM exclusions WHERE post_id=ANY(%s)""",
        (reposts, uid, ids, ids),
    )


def _lock_page(db, j, *, conversation_scope=None, listing_items=None, target=None):
    # Issue these checks under the same writer fence, in lock order, before
    # awaiting any result. The service pipeline needs only one round trip.
    guard(db)
    lease = _lease_check(db, j)
    terminal = _terminal_check(db, j) if j["payload"].get("source") == "fxembed" else None
    current = progress = listing = None
    if j["job_type"] == "status":
        current = mirror_progress.post_access(db, j["payload"])
        reply_check = reply_queue.target_read(db, j["payload"])
        if conversation_scope:
            progress = db.execute("SELECT * FROM source_progress WHERE scope=%s", (conversation_scope,))
    elif j["job_type"] == "timeline":
        current = db.execute(
            """SELECT t.user_id,t.state,t.capture_policy,t.source,t.head_ids,
               CASE WHEN %s THEN (SELECT NOT %s OR u.fx_profile_checked_at>=now()-interval '1 day'
                                  FROM users u WHERE u.user_id=t.user_id) END AS identity_fresh,
               sp.cursor IS NOT NULL AS walking,sp.scope IS NOT NULL AS has_progress,
               sp.pages AS checkpoint_pages,
               CASE WHEN %s AND sp.cursor IS NOT NULL AND sp.observed_from < sp.observed_until THEN
                   ARRAY(SELECT min(e.source_event_id) FROM timeline_events e
                         WHERE e.owner_user_id=t.user_id AND e.event_at IN (sp.observed_from, sp.observed_until)
                         GROUP BY e.event_at HAVING count(*)=1 AND count(e.source_event_id)=1
                         ORDER BY e.event_at)
               END AS checkpoint_ends,
                sp.cursor IS NOT NULL AND sp.pages>0 AND (sp.state='in_progress'
                   OR (sp.state IN ('partial_scan','page_budget') AND %s))
                   AND sp.provider='fxembed' AND sp.mode='timeline' AND sp.target=t.handle
                   AND sp.endpoint='fxembed-v2-profile-'||%s AS active_listing,
               EXISTS (
                   SELECT FROM protected_authors a WHERE a.user_id=t.user_id OR a.handle=t.handle
               ) AS protected FROM targets t LEFT JOIN source_progress sp ON sp.scope=%s
               WHERE t.handle=%s FOR UPDATE OF t""",
            (listing_items is not None and bool(j["payload"].get("recent")), bool(j["payload"].get("refreshProfile")),
             listing_items is not None and bool(j["payload"].get("pageHistory")),
             bool(j["payload"].get("backlog")), j["payload"].get("profileRoute"),
             j["payload"].get("scope", str(j["job_id"])) + ":fxembed",
             j["payload"]["handle"]),
        )
        if listing_items:
            # Prefetch only requested groups in the same round trip as the lease
            # check. Skipping an entire page still advances its source ticket.
            eligible = capture_plan.selected(listing_items, target["capture_policy"])
            listing = _listing_records(db, target["user_id"], eligible)
    if not lease.fetchone():
        raise LostLease()
    if checkpoint_stopped(db, j, terminal=terminal):
        return True, None, None
    row = current.fetchone() if current is not None else None
    if row and j["job_type"] == "status":
        row["reply_allowed"] = reply_queue.allowed(db, j["payload"], j["job_id"], check=reply_check)
    if row and listing is not None:
        if row["capture_policy"] != target["capture_policy"] or row["user_id"] != target["user_id"]:
            # The fetch ran without a writer lock. Recheck against the locked
            # target before deciding which events are new or excluded.
            eligible = capture_plan.selected(listing_items, row["capture_policy"])
            listing = _listing_records(db, row["user_id"], eligible)
        row.update(eligible=eligible, existing=list(listing))
    return False, row, progress


def checkpoint_stopped(db, j, *, terminal=None):
    # Recheck after a lease is granted and again before committing its result.
    # A concurrent visibility change must beat a stale promotion or cursor.
    if j["payload"].get("source") == "fxembed" and (
        terminal if terminal is not None else _terminal_check(db, j)
    ).fetchone():
        guard(db)
        fence(db, j)
        if j["payload"].get("replyQueue"):
            release(db, j, "paused", error="reply_scope_changed")
            return True
        if pending.retire(db, j["job_id"]):
            return True
    # Auto-resumed jobs can wait for 30 minutes before their first probe.
    # Keep the cursor intact if the subject changed during the wait or I/O.
    if "checkpointOwner" not in j["payload"]:
        return False
    timeline = j["job_type"] == "timeline"
    if public_recovery.still_public(db, j["job_id"], timeline=timeline):
        return False
    release(db, j, "paused", error="checkpoint_scope_changed" if timeline else "reply_scope_changed")
    return True


def remember_head(db, payload, route, events):
    # Match only event IDs from this exact public listing. A repost may
    # refer to the same original on multiple timelines.
    head = events[:6]
    if route in ("replies", "statuses", "media"):
        payload.setdefault("listingHeads", {})[route] = head
    db.execute("UPDATE targets SET head_ids=%s WHERE handle=%s AND head_ids IS DISTINCT FROM %s",
               (head, payload["handle"], head))


def _save_anchor(db, j, p, uid, anchor_items):
    target, pid = p["handle"], p["anchorPostId"]
    guard(db)
    fence(db, j)
    if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
        raise SourceError("Excluded account anchor", "anchor_mismatch")
    # A policy change during the anchor lookup applies to this
    # early checkpoint too, before the first timeline request.
    current = db.execute(
        """UPDATE targets SET user_id=%s WHERE handle=%s AND state<>'disabled'
           AND (user_id IS NULL OR user_id=%s) RETURNING capture_policy""",
        (uid, target, uid),
    ).fetchone()
    if not current:
        raise SourceError("Account identity changed", "profile_mismatch")
    ingest_page(
        db,
        {"posts": capture_plan.selected(anchor_items, current["capture_policy"])},
        "fxembed",
        endpoint="fxembed-profile-anchor",
        profile_ids={uid},
    )


_PROFILE_PUBLIC = """NOT EXISTS (SELECT FROM protected_authors a WHERE a.user_id=t.user_id OR a.handle=t.handle)
    AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                    AND (a.user_id=t.user_id OR a.handle=t.handle))"""


def _park_profile_check(db, job, error="checkpoint_scope_changed"):
    """Keep failed optional checks inspectable without reusing or advancing either ticket."""
    guard(db)
    release(db, job, "paused", error=error, update_target=False)
    p = job["payload"]
    # A failed optional read cannot prove a suspension or complete a scan.
    # Only a matching scheduled owner can start a new run at its usual time.
    db.execute(f"""UPDATE targets t SET
                  state=CASE WHEN capture_policy->>'scheduled'='false' OR NOT ({_PROFILE_PUBLIC})
                             THEN 'paused' ELSE 'waiting' END,
                  next_sync=now()+make_interval(secs=>%s)
                  WHERE handle=%s AND user_id=%s AND source='fxembed' AND state='syncing'""",
               (max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))), p["handle"], p["anchorUserId"]))


def _pending_profile(db, job):
    """Consume a verified pair on a reader allowed to do only the identity step."""
    p = job["payload"]
    uid = p["anchorUserId"]
    job["_profileCheck"] = True
    job["_poolStage"] = "profile"
    # Pipeline non-locking checks before I/O. A queued receipt never grants
    # access to a changed, removed or protected subject.
    if not p.get("scope") or p.get("privateUid") or p.get("loginRequired") or p.get("requiresLogin"):
        return _park_profile_check(db, job)
    lease = _lease_check(db, job, lock=False)
    public = db.execute(f"""SELECT t.user_id,t.state,t.source,t.capture_policy,t.head_ids,false AS protected,
            EXISTS(SELECT FROM source_progress WHERE scope=%s) AS has_progress,
            u.fx_profile_checked_at>=now()-interval '1 day' AS fresh
        FROM targets t LEFT JOIN users u ON u.user_id=t.user_id
        WHERE t.handle=%s AND t.user_id=%s AND t.source='fxembed'
          AND {_PROFILE_PUBLIC}""",
                        (p["scope"] + ":fxembed", p["handle"], uid)).fetchone()
    if not lease.fetchone():
        raise LostLease()
    receipt = p["pool"]["awaitProfile"]
    if not receipt or receipt != pool_transfer.profile_receipt(job, public):
        return _park_profile_check(db, job)
    profile = None if public["fresh"] else sources.refresh_profile(p["handle"], uid)
    stopped, current, _ = _lock_page(db, job, listing_items=())
    if stopped:
        return
    if (receipt != pool_transfer.profile_receipt(job, current) or not (profile or current["identity_fresh"])
            or db.execute("""SELECT FROM remote_accounts WHERE resolved_at IS NULL
                             AND (user_id=%s OR handle=%s)""", (uid, p["handle"])).fetchone()):
        return _park_profile_check(db, job)
    if profile:
        save_public_profile(db, p["handle"], profile)
    p.pop("refreshProfile", None)
    return _commit_pool_head(db, job, p, p["headRoute"], (), p["anchors"])


def collect_page(db, j, *, early_profile=False):
    profile = None
    p = j["payload"].copy()
    scope = p.get("scope", str(j["job_id"])) + ":" + p.get("source", "fxembed")
    mode = j["job_type"]
    # Queue independent local reads before the final access check. No network
    # request to an upstream is allowed until all eligibility checks pass.
    progress_read = db.execute("SELECT * FROM source_progress WHERE scope=%s", (scope,))
    if mode == "status":
        access = mirror_progress.post_access(db, p)
        reply_check = reply_queue.target_read(db, p)
    if mode == "timeline":
        tracked_read = db.execute(
            """SELECT t.user_id,t.capture_policy, r.user_id AS prior_uid FROM targets t
               LEFT JOIN remote_accounts r ON r.handle=t.handle
                 AND r.reason='suspended' AND r.resolved_at IS NULL
               WHERE t.handle=%s""",
            (p["handle"],),
        )
    if checkpoint_stopped(db, j):
        return
    progress = progress_read.fetchone() or {}
    if mode == "status":
        access = access.fetchone()
    if mode == "status" and access["locked"]:
        release(db, j, "paused", error=mirror_progress.post_stop_reason(p))
        return
    if mode == "status" and not reply_queue.allowed(db, p, j["job_id"], check=reply_check):
        release(db, j, "paused", error="reply_scope_changed")
        return
    if mode == "status" and reply_queue.automatic(p) and p.get("replyCheck") == "root":
        # Never send a continuation token to a different endpoint. A live
        # root just means the unavailable comments are not evidence of deletion.
        root = sources.single_public_status(p["id"])[0]
        guard(db)
        fence(db, j)
        if not reply_queue.allowed(db, p, j["job_id"]) or not public_recovery.still_public(db, j["job_id"]):
            release(db, j, "paused", error="reply_scope_changed")
            return
        owner = p.get("checkpointOwner") or p.get("replyOwnerId") or p.get("userId")
        if (root.get("author") or {}).get("id") != owner or root["id"] != p["id"]:
            raise SourceError("Conversation owner changed", "root_author_mismatch")
        reply_queue.close(db, j, release, reason="replies_unavailable")
        return
    if mode == "status" and access["excluded"]:
        release(db, j, "succeeded")
        return
    target = p["id"] if mode == "status" else p["handle"]
    uid = p.get("userId")
    resolved_identity = False
    verify_owner = False
    anchored = (
        mode == "timeline"
        and p["source"] == "fxembed"
        and bool(p.get("anchorPostId") or p.get("anchorUserId"))
    )
    anchor_items = []
    route = None
    policy = p.get("capturePolicy", {})
    if mode == "timeline":
        tracked = tracked_read.fetchone()
        if tracked:
            policy = tracked["capture_policy"]
            if _skip_disabled(db, j, policy):
                return
        if anchored:
            if not tracked:
                raise SourceError("Missing tracked account")
            uid = tracked["user_id"]
            if p.get("anchorUserId"):
                if not uid or uid != p["anchorUserId"]:
                    raise SourceError("Account identity changed", "profile_mismatch")
            else:
                pid = p["anchorPostId"]
                if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
                    raise SourceError("Excluded account anchor", "anchor_mismatch")
                uid, anchor_items = resolve_anchor(target, pid, uid)
                p["anchorUserId"] = uid
                resolved_identity = True
                if early_profile:
                    _save_anchor(db, j, p, uid, anchor_items)
                    checkpoint_identity(db, j, p)
                    anchor_items = []
        elif tracked:
            try:
                uid = tracked["user_id"]
                if p["source"] == "fxembed":
                    if not uid:
                        mirror = p.get("mirror") if isinstance(p.get("mirror"), dict) else {}
                        options = {"official_only": True} if mirror else {}
                        if mirror.get("state") == "unconfirmed" and j["attempts"] > 1:
                            options = {}
                        if source_review.current(j):
                            options["official_only"] = True
                        hint = tracked["prior_uid"] or p.get("profileHint")
                        if hint:
                            options["prior_uid"] = hint
                        try:
                            profile = public_profile(target, **options)
                        except UpstreamError as error:
                            if (
                                mirror.get("state") == "unconfirmed"
                                and error.status == 404
                                and not error.retry_after
                            ):
                                raise SourceError(
                                    "Inconclusive public profile", "profile_unconfirmed"
                                ) from error
                            raise
                        uid = profile["id"]
                        resolved_identity = True
                        guard(db)
                        fence(db, j)
                        save_public_profile(db, target, profile)
                        for field, key in (
                            ("statuses", "reportedStatuses"),
                            ("media_count", "reportedMedia"),
                        ):
                            count = profile.get(field)
                            if type(count) is int and 0 <= count < 2**63:
                                p[key] = count
                    # Do not switch the endpoint that issued a continuation cursor.
                    if not progress.get("pages"):
                        anchored = True
                        p["anchorUserId"] = uid
                    # Release the profile write lock before the next HTTP
                    # read even when a legacy job already has a cursor.
                    if early_profile and not tracked["user_id"]:
                        checkpoint_identity(db, j, p)
                else:
                    uid = uid or resolve_account(p["source"], target)
            except (UpstreamError, SourceError) as exc:
                if (
                    p["source"] != "fxembed"
                    or progress.get("pages")
                    or uid
                    or not can_try_alternative(exc)
                ):
                    raise
                # A missing profile can still have a public listing by handle.
                # Keep any cursor on the exact route that issued it.
                verify_owner = True
                j["_missingProfile"] = (
                    isinstance(exc, UpstreamError) and exc.status == 404
                    and not getattr(exc, "pool_blocked", False)
                )
                p["byHandle"] = True
        if (uid and (p.get("pool") or {}).get("awaitProfile") and not progress
                and not source_manager.primary().permits(p.get("headRoute"))
                and source_manager.primary().permits("profile")):
            return _pending_profile(db, j)
        if uid and source_manager.primary().permits("profile") and account_review.due(j, progress):
            reviewing = j.get("last_error_code") in account_review.CODES or p.get("reviewParked")
            try:
                profile = account_review.probe(db, target, uid)
            except UpstreamError as exc:
                # An ordinary missing numeric profile says nothing about the
                # timeline. Never downgrade a suspension check after a pause.
                if reviewing or exc.status != 404 or exc.retry_after:
                    raise
                profile = None
            if reviewing and profile.get("protected") is not False:
                raise SourceError("Inconclusive profile review", "profile_unconfirmed")
            if profile:
                guard(db)
                fence(db, j)
                if reviewing:
                    account_review.recover(db, target, uid, j, p)
                save_public_profile(db, target, profile)
                p.pop("refreshProfile", None)
                if early_profile:
                    checkpoint_identity(db, j, p)
        elif (
            p.pop("refreshProfile", False) and uid and uid == p.get("userId")
            and p["source"] == "fxembed" and not progress.get("pages") and not progress.get("cursor")
            and not p.get("backlog") and not p.get("recoveryRoute") and not j.get("_poolLease")
            and db.execute(
                """SELECT 1 FROM targets t LEFT JOIN users u ON u.user_id=t.user_id
                   WHERE t.handle=%s AND t.user_id=%s AND t.source='fxembed' AND t.state='syncing'
                     AND (u.fx_profile_checked_at IS NULL OR u.fx_profile_checked_at < now()-interval '1 day')
                     AND NOT EXISTS (SELECT FROM protected_authors a WHERE a.user_id=t.user_id OR a.handle=t.handle)
                     AND NOT EXISTS (SELECT FROM remote_accounts a WHERE a.resolved_at IS NULL
                                     AND (a.user_id=t.user_id OR a.handle=t.handle))""",
                (target, uid),
            ).fetchone()
            and (readers := public_sources.head_order(
                public_sources.optional_readers(db, "profile", direct_only=True), "profile",
                optional=True, preferred=source_manager.primary().provider,
            ))
        ):
            # One bounded refresh per ordinary scheduled head. A transient
            # miss should not discard the timeline or overwrite good metadata.
            try:
                with source_manager.select(readers[0]):
                    profile = sources.refresh_profile(target, uid)
            except (provider_limit.Waiting, route_health.Cooling) as exc:
                if getattr(exc, "previous", None) is not None:
                    raise
                profile = None
                readers = ()  # No attempt was made, so don't record a check.
            except (UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError) as exc:
                if not can_try_alternative(exc) or getattr(exc, "pool_blocked", False):
                    raise
            receipt = (p.get("pool") or {}).get("awaitProfile") if profile else None
            if receipt:
                stopped, current, _ = _lock_page(db, j)
                if stopped:
                    return
                if not current or current["protected"] or current["user_id"] != uid:
                    raise SourceError("Account identity changed", "profile_mismatch")
            else:
                guard(db)
                fence(db, j)
            if profile:
                save_public_profile(db, target, profile)
                if receipt and current["has_progress"]:
                    # A cursor appeared during the profile read. Yield to the
                    # current checkpoint without issuing a stale first page.
                    db.execute("""UPDATE jobs SET payload=(payload-'refreshProfile') #- '{pool,awaitProfile}'
                                  WHERE job_id=%s""", (j["job_id"],))
                    release(db, j, "ready", keep_first=True, update_target=False)
                    return
                if receipt and receipt == pool_transfer.profile_receipt(j, current):
                    # The only missing prerequisite was today's identity check.
                    # Both pages and their metrics were committed by the peer.
                    return _commit_pool_head(db, j, p, p["headRoute"], (), p["anchors"])
            elif readers:
                db.execute("UPDATE users SET fx_profile_checked_at=now() WHERE user_id=%s", (uid,))
            if early_profile:
                checkpoint_identity(db, j, p)
        if uid:
            target = "id:" + uid
    # Initial identity and content can require different capabilities. Yield the
    # same job without using a retry or losing first-capture priority.
    node = source_manager.primary()
    if mode == "timeline" and p["source"] == "fxembed" and anchored and uid:
        operation = p.get("profileRoute") or capture_plan.initial_listing(policy)
        if not node.permits(operation) and resolved_identity:
            if anchor_items:
                _save_anchor(db, j, p, uid, anchor_items)
            db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
            release(db, j, "ready", reset=True, keep_first=True, update_target=False)
            j["_listingReady"] = operation
            return
    # Never forward an opaque cursor across issuers, even if a deployment
    # reuses a node ID. A removed issuer restarts only its own pagination.
    restart = mode == "status" and p["source"] == "fxembed" and p.get("mirrorCursor") and not secondary_origin()
    if (p["source"] == "fxembed" and progress.get("cursor") and not j.get("_poolLease")
            and not p.get("mirrorCursor") and p.get("readerIssuer") != (node.issuer if node.peer else None)):
        operation = p.get("profileRoute") if mode == "timeline" else "conversation"
        if any((n.issuer if n.peer else None) == p.get("readerIssuer")
               and (not operation or n.permits(operation)) for n in source_registry.direct()):
            raise SourceError("Original reader is unavailable", "profile_origin_invalid")
        restart = True
        if mode == "timeline":
            # Change only the in-memory candidate. The old progress survives
            # failure; archived posts, listing boundaries and date ranges stay.
            progress = dict(progress, pages=0, cursor=None, seen=[])
            for key in ("pageHistory", "emptyPages", "matchedAnchors", "priorHead", "awaitingHead", "readerIssuer",
                        "boundaryPair", "boundaryTail"):
                p.pop(key, None)
    request_cursor = None if restart else progress.get("cursor")
    conversation = (
        Conversation(
            p.get("ranking", "likes"),
            # Keep the timeline count for history if the conversation omits it.
            reported=p.get("replyExpected") if p.get("replyQueue") else None,
            previous=set(progress.get("reply_ids") or []),
            mirror=bool(request_cursor and p.get("mirrorCursor")),
            prefer_mirror=bool((j.get("lease_owner") or "").startswith("mirror-") and not request_cursor),
            single_source=bool(source_review.current(j)),
            automatic=reply_queue.automatic(p),
            pool_missing=bool(not request_cursor and p.get("replyQueue") and p.get("pool", {}).get("missing")),
            verify_missing=bool(
                not request_cursor and p.get("replyQueue") and not j.get("_poolLease")
                and not p.get("pool", {}).get("status") and not p.get("sourceRefused")
                and not p.get("mirrorCursor") and not p.get("privateUid")
            ),
        )
        if mode == "status" and p["source"] == "fxembed" and policy.get("comments", True)
        else None
    )
    pool_read = bool(conversation and j.get("_poolLease"))
    if pool_read:
        request_cursor = pool_transfer.conversation_page(p.get("pool", {}), target, conversation.ranking)
    if conversation and conversation.mirror and p.get("mirrorIssuer") != digest(
        [secondary_origin(), target, conversation.ranking]
    ):
        raise SourceError("Conversation origin changed", "profile_origin_invalid")
    review = None
    failed = []
    try:
        if mode == "status" and p["source"] == "fxembed" and not policy.get("comments", True):
            items, cursor = sources.single_public_status(
                target, secondary=(j.get("lease_owner") or "").startswith("mirror-")
            ), None
        elif anchored or verify_owner:
            if capture_plan.article_only(policy) and not p.get("profileRoute"):
                if not uid:
                    raise SourceError("Cannot confirm the article author", "profile_unavailable")
                _article_head(p, uid)
            posts_only = policy.get("reply") is False
            review = coverage_review.prepare(db, j, p, progress, uid, policy)
            items, cursor, route = anchored_page(
                uid,
                request_cursor,
                p.get("profileRoute"),
                by_handle=p["handle"] if p.get("byHandle") else None,
                expect_items=bool(p.get("reportedStatuses") or p.get("anchors")),
                **({"review": review} if review else {}),
                **({"posts_first": True} if posts_only and not p.get("profileRoute") and not progress.get("cursor") else {}),
            )
            if review and review.ticket:
                process_mirror(db, j, pool=True, reviewed=review)
                # The normal writer already persisted this attempt and token.
                # A generic 'listing' marker would permanently hide the ticket.
                j.pop("_poolTried", None)
                return
        else:
            items, cursor = fetch_page(
                p["source"],
                mode,
                target,
                request_cursor,
                p.get("window"),
                conversation=conversation,
            )
    except PartialPage as exc:
        items, cursor, failed, route = exc.items, exc.cursor, exc.failures, exc.profile
    stopped, current, latest = _lock_page(db, j, conversation_scope=scope if conversation else None)
    if stopped:
        return
    if mode == "status" and current["locked"]:
        release(db, j, "paused", error=mirror_progress.post_stop_reason(p))
        return
    if mode == "status" and (p.get("replyQueue") or p.get("replyRechecks") or p.get("checkpointOwner")):
        if not current["reply_allowed"]:
            release(db, j, "paused", error="reply_scope_changed")
            return
        expected_owner = p.get("checkpointOwner") or p.get("replyOwnerId", uid)
        # Replies may quote the focal post under the same ID with a different
        # author. Only the direct record is authoritative, including on resumes.
        items = [i for i in items if i["id"] != target or not i.get("_context")]
        if any(
            item["id"] == target and (item.get("author") or {}).get("id") != expected_owner
            for item in items
        ):
            raise SourceError("Conversation owner changed", "root_author_mismatch")
    if mode == "status" and current["excluded"]:
        release(db, j, "succeeded")
        return
    if mode == "timeline":
        # An operator may have changed the strategy while this page was in flight.
        if current:
            policy = current["capture_policy"]
        # Old checkpoint jobs can use a numeric ID without an anchor. Apply
        # the same identity check before both normal and partial-page writes.
        if not uid:
            owners = [item.get("owner") or item["author"] for item in items if not item.get("_context")]
            matching = {o["id"] for o in owners if (o.get("handle") or "").lower() == target.lower()}
            if verify_owner or any(o.get("handle") for o in owners):
                if len(matching) != 1:
                    raise SourceError("Timeline owner could not be verified", "timeline_owner_mismatch")
                uid = matching.pop()
            elif len({o["id"] for o in owners}) > 1:
                raise SourceError("Unexpected timeline owner", "timeline_owner_mismatch")
        if uid:
            items = owned_timeline(items, uid, with_replies=route in (None, "replies"))
            if verify_owner:
                anchored = True
                p["anchorUserId"] = uid
    if mode == "window" and not uid:
        owners = [item.get("owner") or item["author"] for item in items if not item.get("_context")]
        matching = {o["id"] for o in owners if (o.get("handle") or "").lower() == p["handle"].lower()}
        if len(matching) == 1:
            uid = p["userId"] = matching.pop()
            db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
    if p.pop("verifyMissing", False):
        if not any(item["id"] == target and not item.get("_context") and item.get("complete",True)
                   and (item.get("text") or item.get("article") or item.get("media")) for item in items):
            raise SourceError("Recheck missing original post","post_unavailable")
        db.execute("UPDATE jobs SET payload=payload-'verifyMissing' WHERE job_id=%s", (j["job_id"],))
    profile_ids = {uid} if uid else set()
    if mode == "status" and (p.get("replyQueue") or p.get("replyRechecks")):
        profile_ids = set()
    elif mode == "status" and not p.get("mark"):
        profile_ids = {
            item["author"]["id"] for item in items if item["id"] == target and item.get("author")
        }
    if conversation:
        # Exclusions may have changed while the network request was in flight.
        progress = latest.fetchone() or {}
        if restart:
            # Reset pagination only after a successful read. Retain all saved
            # reply IDs and let the new traversal cross overlapping pages once.
            progress.update(cursor=None, seen=[])
            p["replyTraversal"] = []
    if anchored:
        if (
            anchor_items
            and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (p["anchorPostId"],)).fetchone()
        ):
            raise SourceError("Excluded account anchor", "anchor_mismatch")
        if not current or current["user_id"] not in (None, uid):
            raise SourceError("Account identity changed", "profile_mismatch")
    invalid_cursor = anchored and any(f[3] == "invalid_cursor" for f in failed)
    if failed:
        failures = 0
        for sha, pid, record, reason in failed:
            if pid and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
                continue
            if invalid_cursor and reason == "invalid_cursor":
                continue
            failures += 1
            db.execute(
                """INSERT INTO parse_failures(scope,provider,record_hash,post_id,body,error_code)
                          VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    scope,
                    p["source"],
                    sha,
                    pid,
                    Jsonb(record) if record is not None else None,
                    reason,
                ),
            )
        if failures:
            record_progress(
                db,
                scope,
                p,
                mode,
                items,
                progress.get("cursor"),
                progress.get("seen", []),
                "unparsed_records",
                progress.get("pages", 0),
            )
            if conversation:
                capture_replies(
                    db,
                    scope,
                    target,
                    conversation,
                    progress,
                    items,
                    progress.get("cursor"),
                    profile_ids=profile_ids,
                    incomplete=True,
                )
            else:
                ingest_page(db, {"posts": capture_plan.selected(items, policy)}, p["source"], profile_ids=profile_ids)
            release(db, j, "paused", error="unparsed_records")
            return
    if anchored:
        if not p.get("profileRoute"):
            # A media head cannot bound a newly recovered status history (or vice versa).
            incomplete = route == "media" or (route == "statuses" and policy.get("reply", True))
            p["recheckPartial"] = incomplete and p.get("headRoute") not in (
                "statuses",
                "media",
            )
            if route != p.get("headRoute"):
                anchors = p.get("listingHeads", {}).get(route, [])
                p.update(recent=bool(anchors), anchors=anchors)
            p["headRoute"] = route
        p = {**p, "profileRoute": route}
        if route in ("replies", "statuses"):
            p["listedStatuses"] = True
        if anchor_items and not any(x["id"] == p["anchorPostId"] for x in items):
            # The seed is archived even when the media listing contains no text posts.
            ingest_page(
                db,
                {"posts": capture_plan.selected(anchor_items, policy)},
                "fxembed",
                endpoint="fxembed-profile-anchor",
                profile_ids=profile_ids,
            )
    if mode == "timeline" and uid:
        db.execute(
            "UPDATE targets SET user_id=%s WHERE handle=%s AND user_id IS NULL",
            (uid, p["handle"]),
        )
    if review:
        coverage_review.save(db, j, p, review, policy, items)
    if mode == "status" and p.get("mark"):
        for item in items:
            if item["id"] == p["id"]:
                item[p["mark"]] = True
    supplement = False
    events = [i.get("eventId") or i["id"] for i in items if not i.get("_context")]
    signature = None
    duplicate_page = False
    # Both checks see the fenced state. Ingestion adds neither exclusions
    # nor older timeline cursors, so overlap them with the receipt read.
    removed = _progress_exclusions(db, items)
    history = (
        _pending_history(db, j, p, uid, route, cursor)
        if anchored and cursor and not p.get("backlog") else None
    )
    if not j.get("_poolLease"):
        if node.peer and cursor and not (conversation and conversation.mirror):
            p["readerIssuer"] = node.issuer
        else:
            p.pop("readerIssuer", None)
    if conversation:
        if conversation.mirror:
            p["mirror"] = {"state": "handoff", "added": 0}
            p["mirrorIssuer"] = digest([secondary_origin(), target, conversation.ranking])
        else:
            p.pop("mirrorIssuer", None)
        if conversation.mirror or p.pop("mirrorCursor", None) or node.peer or restart:
            p["mirrorCursor"] = conversation.mirror
            db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
        db.execute(
            "INSERT INTO source_progress(scope,state) VALUES (%s,'in_progress') ON CONFLICT DO NOTHING",
            (scope,),
        )
        pool = p.get("pool", {})
        if pool_read:
            # The two walks share durable reply IDs, not cursor or cycle
            # detection. Each can pass over the other's saved prefix once.
            traversed = set(pool.get("traversed", [])) if request_cursor else set()
            checkpoint = dict(progress, cursor=pool.get("next"), seen=[pool.get("next")])
            ticket = capture_replies(
                db, scope, target, conversation, checkpoint, items, conversation.pool_next, job_id=j["job_id"],
                profile_ids=profile_ids, traversed=traversed,
            )
            p["pool"] = pool_transfer.conversation_checkpoint(
                pool, target, conversation.ranking, ticket, traversed, conversation.saved_count
            )
            pool_transfer.defer_page(p["pool"], conversation.pool_retry_at)
            supplement = bool(ticket or conversation.pool_supplement)
            cursor = None
        else:
            revisiting = p.get("replyRechecks") or "replyTraversal" in p or pool.get("status")
            traversed = set(p.pop("replyTraversal", [])) if revisiting else None
            cursor = capture_replies(
                db, scope, target, conversation, progress, items, cursor, profile_ids=profile_ids, job_id=j["job_id"],
                traversed=traversed,
            )
            if traversed is not None and cursor:
                p["replyTraversal"] = sorted(traversed)
            if conversation.pool_supplement:
                p["pool"] = {**pool, "status": True}
                supplement = True
                cursor = None
            elif pool.get("next") and not cursor:
                p["pool"] = {k: pool[k] for k in ("status", "paged", "added", "pages") if k in pool}
        if (not supplement and not cursor and not request_cursor and not progress.get("pages")
                and conversation.automatic and conversation.positive_count and conversation.has_replies
                and not conversation.replies and not conversation.unavailable
                and not conversation.branches and not p.get("replyCheck")):
            # An empty list contradicting a live counter gets one more look.
            # Terminal tombstones and completed visible subsets need no scan.
            p["replyCheck"] = "empty"
            supplement = True
            db.execute("UPDATE source_progress SET reply_state='partial' WHERE scope=%s", (scope,))
        finished_check = p.pop("replyCheck", None) if j["payload"].get("replyCheck") else None
        if supplement or traversed is not None or j.get("_poolLease") or finished_check:
            db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
    elif anchored:
        endpoint = "fxembed-v2-profile-" + route
        ingest_page(db, {"posts": capture_plan.selected(items, policy)}, "fxembed", endpoint=endpoint, profile_ids=profile_ids)
        # Empty tail cursors and rotating cursors that replay the same events
        # must not hold up the other public feeds. Allow one gap with a new cursor.
        p["emptyPages"] = 0 if events else p.get("emptyPages", 0) + 1
        if p["emptyPages"] >= 2 or (not events and cursor in progress.get("seen", [])):
            cursor = None
        if events and cursor:
            signature = digest(sorted(set(events)))
            duplicate_page = signature in p.get("pageHistory", [])
        if (
            not cursor
            and not invalid_cursor
            and route not in ("media", "articles")
            and not (review and review.supplement_only)
            and not p.get("mediaSweepQueued")
            and not p.get("recent")
            and not p.get("recoveryRoute")
            and not capture_plan.article_only(policy)
            and not p.get("sweepsQueued")
            and public_sources.can_finish_listing("media")
        ):
            supplement = True
            p.update(profileRoute="media", emptyPages=0, pageHistory=[])
    else:
        ingest_page(db, {"posts": capture_plan.selected(items, policy)}, p["source"], profile_ids=profile_ids)
    if mode in ("timeline", "status"):
        record_success(db, {**j, "payload": p}, items, profile)
    if mode == "timeline" and policy.get("comments", True):
        reply_queue.observe(db, j, uid, capture_plan.selected(items, policy))
    seen = [] if supplement else list(progress.get("seen", []))
    pages = progress.get("pages", 0) + 1
    cycle = bool(cursor and (cursor in seen or cursor == progress.get("cursor")))
    stalled = cycle or duplicate_page or invalid_cursor
    joined = False
    if stalled:
        # Keep the input token, never rewind to a stale output token.
        cursor = progress.get("cursor")
    elif cursor and history is not None and history.fetchone() is not None:
        # The new head is saved. Leave the original job, retry budget, pause
        # and input token intact, even at the new job's page budget boundary.
        joined = True
        cursor = None
    elif cursor:
        seen.append(cursor)
        if signature:
            # Only remember pages that advanced. A stalled page may later be
            # returned with a repaired cursor and must be allowed through.
            p["pageHistory"] = [*p.get("pageHistory", [])[-31:], signature]
    more = bool(cursor or supplement)
    at_limit = more and source_schedule.yield_turn(pages)
    old_head = p.pop("priorHead", None)
    pair = p.pop("boundaryPair", None) if pages >= 2 else None
    tail = p.pop("boundaryTail", None)
    if (anchored and pages == 1 and p.get("recent") and not failed
            and route in ("replies", "statuses") and p.get("anchors")
            and p.get("anchors") == p.get("listingHeads", {}).get(route)
            and len(p["anchors"]) == 6):
        old_head = p["anchors"]
        listing_boundary.keep_tail(p, old_head, events)
    if mode == "timeline" and not p.get("backlog") and (pages == 1 or p.pop("awaitingHead", False)):
        if events:
            remember_head(db, p, route, events)
        elif cursor and not stalled:
            p["awaitingHead"] = True
    remaining = set(p.get("anchors", [])) - set(events)
    recent_end = joined or (p.get("recent") and bool(p.get("anchors")) and not remaining and pages >= 2)
    if (anchored and old_head and remaining and cursor and not failed and not stalled and not joined
            and current["state"] == "syncing" and current["source"] == "fxembed" and not current["protected"]
            and route == p.get("headRoute") and (route == "replies" or policy.get("reply") is False)):
        if len(p["anchors"]) > 1:
            # Only retain the original six until the first page after a possible gap.
            p["priorHead"] = old_head
        elif listing_boundary.crossed(db, j, uid, route, old_head, p["anchors"], events,
                                      pair=pair, tail=tail, history=p.get("pageHistory")):
            p["skippedAnchor"] = p["anchors"][0]
            recent_end = True
    if recent_end:
        at_limit = False
    if p.get("recent") and p.get("anchors") and not recent_end:
        # Keep one previous anchor on a first-page match to avoid a lone pin
        # ending a scan before the next page. Seeing no more anchors is safe
        # once all anchors matched on that first page and a second page was read.
        p = {**p, "anchors": sorted(remaining), "matchedAnchors": not remaining}
    saved = p.get("pool", {})
    if (anchored and pages == 1 and signature and not stalled and not joined and not failed
            and current["state"] == "syncing" and current["source"] == "fxembed" and not current["protected"]
            and _matched_head(p, route, uid) and pool_transfer.confirms_head(saved, uid, route, signature)):
        # The direct page matched every anchor. The peer's different
        # second page is already committed. Keep each issuer's count.
        p["pool"] = {k: saved[k] for k in ("uid", "route", "pages", "added", "paged", "profile") if k in saved}
        p["pool"].update(listing=True, outcome="recent_scan")
        recent_end = True
        at_limit = False
    if p.get("matchedAnchors") and pages >= 2 and not remaining:
        recent_end = True
        at_limit = False
    if mode == "timeline":
        # Legacy inline supplements are now stored separately per author and listing.
        p.pop("supplementPage", None)
        db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
    if invalid_cursor:
        state = "invalid_cursor"
    elif stalled:
        state = "repeated_cursor" if cycle else "repeated_page"
    elif at_limit:
        state = "page_budget"
    else:
        state = "recent_scan" if recent_end else ("in_progress" if more else "endpoint_exhausted")
    if anchored and not p.get("recoveryRoute") and not p.get("articleHead") and state in ("endpoint_exhausted", "recent_scan"):
        if not p.get("listedStatuses"):
            state = "media_only"
            # Articles get their own cursor and never establish full coverage.
            schedule_sweeps(db, j, p, articles_only=True)
        elif p.get("headRoute") == "statuses" and policy.get("reply", True):
            state = "posts_only"
    if pool_read and supplement:
        # Resume this issuer's saved position on failure without replaying
        # its earlier requests. Pool tickets never enter source_progress.
        cursor, seen = progress.get("cursor"), progress.get("seen") or []
    record_progress(db, scope, p, mode, items, cursor, seen, state, pages, removed=removed)
    if anchored:
        db.execute("UPDATE source_progress SET endpoint=%s WHERE scope=%s", (endpoint, scope))
    if more and not stalled and not recent_end and (anchored or conversation):
        # The hint travels only with this lease. Publish it after COMMIT,
        # never from a rolled-back pipeline or after a failed fence.
        delay = source_schedule.page_interval()
        if pool_read and p.get("pool", {}).get("next"):
            delay = max(delay, p["pool"].get("retryAt", 0) - time())
        j["_pageWake"] = monotonic() + delay
    if anchored and stalled:
        schedule_sweeps(db, j, p)
        retry = not (p.get("stallRetried") or p.get("recoveryRoute"))
        p["stallRetried"] = True
        db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
        defer_history(db, j, p, state, retry=retry)
    elif anchored and at_limit:
        # The page is durable. Release the author and rotate at the normal
        # page cadence, without claiming that a provider asked us to wait.
        defer_history(db, j, p, state, retry=True, delay=source_schedule.page_interval())
    elif conversation and at_limit and not stalled:
        release(db, j, "ready", delay=source_schedule.page_interval(), error=state, reset=True)
    elif stalled or at_limit:
        release(db, j, "paused", error=state)
    elif not more or recent_end:
        # The first and last page can be the same. Use this page's coverage
        # flags when recording completion of a deferred one-time head.
        finished = {**j, "payload": p} if anchored else j
        release(db, finished, "succeeded", partial=state in ("media_only", "posts_only"))
        if anchored and p.get("recheckPartial") and not p.get("backlog") and not p.get("coverageReview"):
            # One early retry per degraded period. Schedule relative to completion,
            # preserving shorter custom intervals and all provider cooldowns.
            db.execute(
                """UPDATE targets SET next_sync=least(next_sync,clock_timestamp()+interval '5 minutes')
                   WHERE handle=%s AND state='waiting'""",
                (p["handle"],),
            )
    else:
        release(
            db,
            j,
            "ready",
            delay=source_schedule.page_interval(),
            reset=True,
            # A gap or a page entirely outside the selected policy is not
            # the requested head. Give it one more turn, never a whole walk.
            keep_first=(
                mode == "timeline" and j["priority"] == FIRST_CAPTURE and pages == 1
                and not any(not row.get("_context") for row in capture_plan.selected(items, policy))
            ),
        )


def _matched_increment(payload, current, route):
    # An official first page matched *all* old anchors, then lost its
    # continuation. A history walk or missing anchor must keep going.
    return (
        current["active_listing"] and current["checkpoint_pages"] == 1 and current["state"] == "syncing"
        and _matched_head(payload, route, current["user_id"])
    )


def _matched_head(payload, route, uid):
    return (
        route in ("replies", "statuses") and route == payload.get("profileRoute") == payload.get("headRoute")
        and payload.get("recent") and payload.get("matchedAnchors") and payload.get("anchors") == []
        and payload.get("listedStatuses") and payload.get("listingHeads", {}).get(route)
        and payload.get("userId") == payload.get("anchorUserId") == uid
        # coverageCheck records the *previous* run. Only a new, complete
        # replies head from the issuer can supersede that reduced coverage.
        and (not payload.get("coverageCheck") or (
            route == "replies" and payload["coverageCheck"] in ("media_only", "posts_only")
            and payload.get("recheckPartial") is False
        ))
        and not any(payload.get(k) for k in ("backlog", "recoveryRoute", "publicReview", "anchorPostId",
                                              "recheckPartial", "coverageReview",
                                              "coverageFollowup", "byHandle", "forceNext"))
    )


def _finish_pool_listing(db, job, payload, route, items, pages, *, state="endpoint_exhausted", matched=False):
    scope = payload["scope"] + ":fxembed"
    dates = payload["pool"].pop("observed", [])
    # A pair of different empty tickets looks like a replay to advance().
    # Record the verified conclusion, not the preliminary stop condition.
    payload["pool"].update(listing=True, outcome=state)
    db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(payload), job["job_id"]))
    if matched:
        # The locked checkpoint remains resumable by its issuer. Its cursor,
        # page count and cycle history must not describe the peer's walk.
        first, last = dates or (None, None)
        db.execute("""UPDATE source_progress SET state=%s,updated_at=now(),
                      observed_from=least(observed_from,%s),observed_until=greatest(observed_until,%s)
                      WHERE scope=%s""", (state, first, last, scope))
    else:
        record_progress(db, scope, payload, "timeline", items, None, [], state, pages, observed=dates)
        db.execute("UPDATE source_progress SET endpoint=%s WHERE scope=%s", ("fxembed-v2-profile-" + route, scope))
    release(db, job, "succeeded", partial=state in ("posts_only", "media_only"))
    return True


def _checkpoint_listing(db, job, payload, current, previous, items, token):
    """Finish a public handoff only with evidence for the same owner, route and scope."""
    saved = payload["pool"]
    route = saved["route"]
    if (not current["active_listing"] or route not in ("statuses", "replies", "media")
            or not payload.get("scope") or payload.get("profileRoute") != route
            or payload.get("anchorUserId") != current["user_id"]
            or payload.get("userId", current["user_id"]) != current["user_id"]
            or any(k in payload for k in ("byHandle", "anchorPostId", "publicReview", "reviewParked",
                                          "sourceRefused", "coverageFollowup", "privateUid", "requiresLogin",
                                          "loginRequired", "mark"))):
        return False
    side = payload.get("recoveryRoute")
    if side:
        if side != route or not payload.get("backlog") or payload.get("recent"):
            return False
    elif (payload.get("headRoute") != route or not payload.get("listedStatuses")
          or (not payload.get("backlog") and current["state"] != "syncing")):
        return False
    proof = pool_transfer.checkpoint_coverage(
        payload, previous, saved, items, token, first_page=current["checkpoint_pages"] == 1,
        ends=current["checkpoint_ends"],
    )
    if not proof:
        return False
    if not side:
        if route == "statuses" and current["capture_policy"].get("reply", True):
            proof = "posts_only"
        if not payload.get("recent") and not payload.get("mediaSweepQueued"):
            schedule_sweeps(db, job, payload)
    payload["pool"] = {k: saved[k] for k in ("uid", "route", "paged", "pages", "added", "priorPages", "observed")
                       if k in saved}
    return _finish_pool_listing(db, job, payload, route, items, saved["pages"], state=proof, matched=True)


def _commit_pool_head(db, job, payload, route, items, head_ids, *, state="recent_scan", matched=False):
    saved = payload["pool"]
    remember_head(db, payload, route, head_ids)
    payload.update(profileRoute=route, headRoute=route, listedStatuses=True, anchors=[])
    payload["pool"] = {k: saved[k] for k in ("uid", "route", "paged", "pages", "added", "observed") if k in saved}
    return _finish_pool_listing(db, job, payload, route, items, saved["pages"], state=state, matched=matched)


def _first_pool_listing(db, job, payload, uid, route, items, token, saved, previous, verified, current, *,
                        matched=False, article_sweep=False):
    """A peer can certify an independent walk or confirm an already matched incremental head."""
    policy = current["capture_policy"]
    # A failed head without an official checkpoint may finish on a verified
    # pool walk. Admission still owns the target hold and the retry deadline.
    error = job["last_error_code"]
    permit = payload.get("publicHandoff") or {}
    if error and not (
        (permit.get("job") == job["job_id"] and permit.get("error") == error
         and source_registry.anonymous(permit.get("failed")))
        or (error == "http_429" and job["attempts"] > 0)
    ):
        return False
    if not verified or payload.get("publicReview") or payload.get("anchorPostId"):
        return False
    terminal = pool_transfer.verified_tail(previous, saved, items, token, article_sweep=article_sweep)
    if (route == "articles" and terminal and payload.get("anchorUserId") == uid
            and (article_sweep or (payload.get("articleHead") and capture_plan.article_only(policy)))):
        return _finish_pool_listing(db, job, payload, route, items, saved["pages"])
    if (route == "statuses" and payload.get("backlog") and payload.get("repliesScope")
            and payload.get("mediaSweepQueued") and not payload.get("recoveryRoute")
            and payload.get("anchorUserId") == uid and policy.get("reply") is False):
        if terminal:
            payload["listedStatuses"] = True
            return _finish_pool_listing(db, job, payload, route, items, saved["pages"])
        return False
    if payload.get("backlog") and payload.get("recoveryRoute") == route and route in ("media", "statuses"):
        # The caller checked for an existing source_progress under the
        # writer fence. This side job has no other cursor or account timer.
        if terminal and not payload.get("recent") and payload.get("anchorUserId") == uid:
            return _finish_pool_listing(db, job, payload, route, items, saved["pages"])
        return False
    head = payload.get("headRoute", "replies") if route == "media" else route
    if head == "statuses" and policy.get("reply", True):
        return False
    if payload.get("recent") and not payload.get("backlog"):
        pool_transfer.save_terminal_head(previous, saved, items, terminal)
        heads = payload.get("listingHeads", {})
        prior = payload.get("headRoute")
        # A scheduled run can restore replies after the last official scan
        # degraded to posts/media. Compare the peer with the old *replies*
        # anchors. The target must still hold the fallback head at commit.
        restored = (
            not matched and not payload.get("profileRoute") and payload.get("refreshProfile")
            and route == ("replies" if policy.get("reply", True) else "statuses")
            and prior != route and prior in ("media", "statuses")
            and payload.get("coverageCheck") == ("media_only" if prior == "media" else "posts_only")
            and payload.get("anchors") and payload["anchors"] == heads.get(prior)
        )
        anchors = heads.get(route) if matched or restored else payload.get("anchors")
        full_restore = restored and not anchors
        history = payload.get("pageHistory", [])
        witnessed = matched and len(history) == 1 and (
            pool_transfer.confirms_head(saved, uid, route, history[0])
            or pool_transfer.confirms_between_pages(previous, saved, history[0])
        )
        if matched and not witnessed and previous.get("pages") and previous.get("matchedHead") != anchors:
            return False
        if (route not in ("replies", "statuses") or (route != prior and not restored)
                or payload.get("userId") != uid or payload.get("anchorUserId") != uid
                or (not anchors and not full_restore) or heads.get(route) != anchors
                or (payload.get("coverageCheck") and not (matched or restored))
                or any(payload.get(k) for k in ("recoveryRoute", "coverageReview",
                                                 "coverageFollowup", "byHandle", "forceNext"))):
            return False
        if full_restore:
            head_ids = pool_transfer.restored_head(previous, saved, items, token, terminal)
        else:
            head_ids = anchors if witnessed else pool_transfer.recent_head(
                previous, saved, items, token, anchors, matched=matched, terminal=terminal,
                prior_terminal=payload.get("priorTerminal", {}).get(route) if restored else None,
            )
        gap = None
        if (not matched and not head_ids and previous.get("walkData") and saved.get("recentHead")
                and saved.get("remaining") == previous.get("remaining") and saved["pages"] <= 6
                and listing_boundary.crossed(db, job, uid, route, anchors, saved["remaining"], [
                    row.get("eventId") or row["id"] for row in items if not row.get("_context")
                ], history=saved.get("seen"), peer_head=saved["recentHead"])):
            head_ids = saved["recentHead"]
            gap = saved["remaining"][0]
        if not matched and not head_ids and not restored and not history and saved.get("pages") == 2:
            pair = pool_transfer.replacement_pair(job["job_id"], uid, route, anchors, previous, saved)
            if pair:
                payload["boundaryPair"] = pair
        if matched and saved.get("recentHead"):
            saved["matchedHead"] = anchors
        # The locked target and profile freshness were read in _lock_page,
        # before ingestion of the listing. A post is not a profile refresh.
        expected = payload["anchors"] if restored else anchors
        if (not head_ids or current["state"] != "syncing" or current["user_id"] != uid
                or current["head_ids"] != expected):
            return False
        if not current["identity_fresh"]:
            if (head_ids == expected and not gap
                    and (source_admission.direct_permits("profile") or source_registry.source("pool").permits("profile"))
                    and (receipt := pool_transfer.profile_receipt(job, current))):
                saved["awaitProfile"] = receipt
            return False
        if gap:
            payload["skippedAnchor"] = gap
        state = "endpoint_exhausted" if full_restore else "recent_scan"
        return _commit_pool_head(db, job, payload, route, items, head_ids, state=state, matched=matched)
    if (route not in ("replies", "statuses", "media")
            or payload.get("recent") or payload.get("backlog") or payload.get("recoveryRoute")
            or (job["priority"] != FIRST_CAPTURE and not previous.get("primary"))):
        return False
    events = [row.get("eventId") or row["id"] for row in items if not row.get("_context")]
    if not terminal and not token and route != "media" and payload.get("reportedStatuses") != 0:
        return False
    if token and not saved.get("next") and not terminal:
        return False  # duplicate, invalid, or stalled page
    if route != "media" and events and route not in payload.get("listingHeads", {}):
        remember_head(db, payload, route, events)
    payload.update(anchorUserId=uid, userId=uid, headRoute=head, listedStatuses=True)
    saved["primary"] = True
    if saved.get("next"):
        return False
    if route != "media" and public_sources.can_finish_listing("media"):
        # Media is a separate listing. Both lanes may pick up this stage.
        payload.update(profileRoute="media", pool={"primary": True, "priorPages": saved["pages"],
                                                   "added": saved["added"], "observed": saved.get("observed", [])})
        return False
    payload["profileRoute"] = route
    pages = previous.get("priorPages", 0) + saved["pages"]
    saved["pages"] = pages
    return _finish_pool_listing(db, job, payload, route, items, pages)


def process_mirror(db, j, *, pool=False, reviewed=None):
    """Prepare an independent account or fill gaps without changing its official cursor."""
    p = j["payload"]
    name = p["handle"]
    target_read = db.execute(
        """SELECT user_id, capture_policy, EXISTS(SELECT FROM protected_authors a WHERE a.user_id=t.user_id OR a.handle=t.handle) AS protected
           FROM targets t WHERE handle=%s""", (name,)
    )
    if checkpoint_stopped(db, j):
        return
    target = target_read.fetchone()
    if not target:
        raise SourceError("Tracked account was removed", "profile_mismatch")
    uid = target["user_id"]
    if _skip_disabled(db, j, target["capture_policy"]):
        return
    if uid and not p.get("profileRoute") and capture_plan.article_only(target["capture_policy"]):
        _article_head(p, uid)
    expected = p.get("anchorUserId") or p.get("userId")
    profile = items = cooldown = None
    p.pop("supplementPage", None)
    page, saved = {}, {}
    next_token = None
    retry, limited = False, 0
    state, added = "unavailable", 0
    listed = set()
    listing_info = {}
    route = p.get("profileRoute")
    variant = route if route in ("media", "articles") else "statuses"
    if pool:
        j["_poolStage"] = "listing" if uid else "profile"
        previous = p.get("pool", {})
        if variant == "articles" and (
            not uid or not pool_client.articles_enabled() or p.get("recoveryRoute", "articles") != "articles"
        ):
            raise SourceError("Ineligible article scope", "pool_unavailable")
        if not route:
            variant = previous.get("route") if previous.get("next") else None
            if variant not in ("statuses", "replies"):
                variant = capture_plan.initial_listing(target["capture_policy"])
        elif route == "replies":
            variant = "replies"
        if previous.get("awaitProfile") and not route and p.get("anchorUserId"):
            return _pending_profile(db, j)
        if previous.get("route") and previous["route"] != variant:
            # Official finished the prior listing. Drop its ticket and cycle
            # history even on failure, but preserve cumulative accounting.
            if previous.get("uid") != uid or not uid:
                raise SourceError("Timeline owner changed", "profile_mismatch")
            previous = p["pool"] = {
                "uid": uid, "route": variant,
                "priorPages": previous.get("priorPages", 0) + previous.get("pages", 0),
                **{k: previous[k] for k in ("profile", "added") if k in previous},
            }
        if previous.get("listing") and previous.get("paged"):
            raise SourceError("Ineligible pool stage", "pool_unavailable")
    try:
        if target["protected"]:
            raise SourceError("Protected profile", "profile_protected")
        if expected and expected != uid:
            raise SourceError("Timeline owner changed", "profile_mismatch")
        if reviewed is not None:
            if (not pool or previous or uid != reviewed.uid or variant != reviewed.route
                    or reviewed.job_id != j["job_id"] or not reviewed.listing.get("verified")
                    or not pool_client.valid_ticket(reviewed.ticket)):
                raise SourceError("Pool head no longer matches the job", "profile_mismatch")
            listing_info = reviewed.listing
            items = owned_timeline(reviewed.items, uid, with_replies=variant == "replies")
            next_token = reviewed.ticket
        elif not uid:
            profile = public_profile(name, secondary_only=True)
        else:
            # Never reuse a primary cursor, even for the same numeric user ID.
            if pool:
                token = pool_transfer.page(previous)
                added = previous.get("added", 0)
            else:
                saved = mirror_progress.checkpoint(db, uid, variant)
                page = saved.get("page") or {}
                added = page.get("added", 0)
                token = MirrorPage(page.get("issuer"), page.get("token")) if page else None
            rows, next_token = fetch_page(
                "fxembed", "timeline", "id:" + uid, token, profile=variant, secondary=True,
                **({"listing_info": listing_info} if pool else {}),
            )
            items = owned_timeline(rows, uid, with_replies=variant == "replies")
    except UpstreamError as exc:
        if not uid and exc.status == 404 and j["priority"] == FIRST_CAPTURE:
            j["_missingProfile"] = True
            raise
        if (pool or source_review.current(j) or getattr(exc, "generic_forbidden", False)
                or getattr(exc, "provider_only", False)):
            raise
        if exc.status in (401, 402, 403):
            exc.provider = "fxembed_mirror"
            scope = p.get("scope", str(j["job_id"])) + ":fxembed"
            # A refusal must never launch a new equivalent request. An
            # independent, already open official traversal can still finish.
            if not uid or db.execute(
                "SELECT FROM source_progress WHERE scope=%s AND cursor IS NOT NULL", (scope,)
            ).fetchone() is None:
                raise
        if exc.status == 429 or exc.retry_after:
            limited = exc.retry_after or provider_limit.DELAYS[0]
            state = "limited"
            if not getattr(exc, "limit_recorded", False):
                cooldown = limited
        else:
            retry = exc.status == 408 or 500 <= exc.status < 600
    except SourceError as exc:
        if pool or source_review.current(j):
            raise
        retry = getattr(exc, "retryable", False)
        if not uid and exc.code == "profile_unconfirmed":
            # Let the official worker check the exact numeric profile. Never
            # bind, request a timeline by ID or infer access from a mirror hint.
            state = "unconfirmed"
            if getattr(exc, "remote_uid", None):
                p["profileHint"] = exc.remote_uid
        if exc.code in ("profile_protected", "profile_login_required", "profile_restricted", "profile_mismatch"):
            raise
    except (ValueError, OSError, urllib3.exceptions.HTTPError):
        if pool or source_review.current(j):
            raise
        retry = True
    articles = variant == "articles" and (pool or j.get("_poolTried") == "listing")
    stopped, current, _ = _lock_page(db, j, listing_items=None if articles else items, target=target)
    if stopped:
        return
    if (current and current["source"] == "fxembed" and not current["protected"]
            and current["state"] in ("syncing", "waiting", "ready") and current["user_id"] == uid):
        if profile:
            save_public_profile(db, name, profile)
            state = "profile"
            for field, key in (("statuses", "reportedStatuses"), ("media_count", "reportedMedia")):
                count = profile.get(field)
                if type(count) is int and 0 <= count < 2**63:
                    p[key] = count
        elif uid:
            new_count = duplicates = excluded = 0
            eligible, removed = [], set()
            if items:
                # Advance on the entire source page, even if all of it is filtered.
                # An archived original need not be on this owner's timeline.
                unlinked = {}
                if articles:
                    eligible = capture_plan.selected(items, current["capture_policy"])
                    eligible, known, removed = pool_transfer.filter_articles(db, uid, eligible)
                else:
                    eligible, known = current["eligible"], set()
                    for row in current["existing"]:
                        known.add(row["post_id"])
                        if row["removed"]:
                            removed.add(row["post_id"])
                        elif row["unlinked_author"]:
                            unlinked[row["post_id"]] = row["unlinked_author"]
                # Classify unique list entries before saving context. A quote can
                # appear earlier on this very page than its standalone post.
                listed = {item["id"] for item in eligible if not item.get("_context")}
                links = {
                    i["id"] for i in eligible if i.get("kind") == "repost" and not i.get("_context")
                    and i["id"] not in removed and unlinked.get(i["id"]) == i["author"]["id"]
                }
                new_count = len(listed - known) + len(links)
                excluded = len(listed & removed)
                duplicates = len(listed) - new_count - excluded
                added += new_count
                fresh = []
                include = False
                for item in eligible:
                    if not item.get("_context"):
                        include = item["id"] not in known
                        if item.get("kind") == "repost" and item["id"] in links:
                            # ingest_page records the missing event against the shared
                            # original. Do not re-import the existing quote tree.
                            fresh.append(item)
                            links.remove(item["id"])
                    if include and item["id"] not in known:
                        fresh.append(item)
                        known.add(item["id"])
                if fresh:
                    ingest_page(
                        db,
                        {"posts": fresh},
                        "fxembed",
                        endpoint="fxembed-v2-profile-" + variant,
                        profile_ids={uid},
                    )
                    if current["capture_policy"].get("comments", True):
                        reply_queue.observe(db, j, uid, fresh)
            if items is not None:
                state = "supplement"
                queue_metrics.saved_listing(new_count, duplicates=duplicates, excluded=excluded)
            if not pool:
                mirror_progress.save(
                    db, uid, variant, saved, items, next_token, added, retry=retry, limited=limited,
                )
    if cooldown:
        db.execute(
            """INSERT INTO provider_cooldowns VALUES ('fxembed_mirror',clock_timestamp()+make_interval(secs=>%s))
                     ON CONFLICT(provider) DO UPDATE SET retry_at=greatest(provider_cooldowns.retry_at,excluded.retry_at)""",
            (cooldown,),
        )
    if limited:
        mirror_progress.hold(db, p, "fxembed_mirror")
    if page and state == "unavailable" and added:
        state = "supplement"
    if pool:
        if uid and state == "supplement":
            verified = listing_info.get("verified")
            if variant == "articles":
                # An omitted, repeated or excluded entry invalidates the proof
                # for the entire walk. Useful bodies are still stored above.
                verified = verified and not excluded and len(listed) == len(items)
            article_sweep = (
                verified and variant == "articles" and p.get("recoveryRoute") == "articles"
                and p.get("backlog") and p.get("anchorUserId") == uid
                and capture_plan.enabled(current["capture_policy"], "article")
                and not current["has_progress"] and not j["last_error_code"]
                and not previous.get("priorPages") and not previous.get("failures")
                and not any(k in p for k in ("recent", "publicReview", "anchorPostId", "articleHead", "privateUid"))
            )
            p["pool"] = pool_transfer.advance(
                previous, uid, variant, items, next_token, added, source_schedule.quantum(),
                park_known=bool(listing_info.get("verified") and variant in ("replies", "statuses")
                                and p.get("refreshProfile") and p.get("userId") == p.get("anchorUserId") == uid),
                article_sweep=article_sweep,
                known_page=bool(items) and not new_count if variant == "articles" else bool(
                    p.get("recent") and not current["walking"]
                    and not p.get("backlog") and not p.get("recoveryRoute")
                    and not p.get("publicReview")
                    and not j["last_error_code"] and duplicates and not new_count
                ),
            )
            if p.get("boundaryPair") and (added != 1 or p["pool"].get("outcome") not in (None, "known")):
                p.pop("boundaryPair")
            pool_transfer.defer_page(p["pool"], listing_info.get("retryAt"))
            matched = _matched_increment(p, current, variant)
            # An outage can end while two independent walks overlap. After
            # two duplicate-only pages, yield to the recovered cursor. Retain
            # the exact pool ticket for another outage, including its budget.
            if (current["walking"] and p["pool"].get("next") and duplicates and not new_count
                    and not previous.get("primary") and not p.get("publicReview")):
                p["pool"]["overlap"] = True
                if previous.get("overlap"):
                    p["pool"]["standby"] = True
                    p["pool"].pop("holdUntil", None)
                    if matched:
                        # With incomplete proof leave both continuations in
                        # place. A route outage is not a reason to replay 50
                        # more pages of an already anchored incremental scan.
                        p["pool"]["matchedOverlap"] = True
            if previous.get("priorPages"):
                p["pool"]["priorPages"] = previous["priorPages"]
            can_finish = not current["has_progress"] or matched
            if (not verified and listing_info.get("comparePage") and current["active_listing"]
                    and variant == "replies" and next_token):
                # Independent corroboration is scoped to this exact archived
                # page. Gaps, shifted boundaries and a truncated history fail
                # closed. Never use it to certify a new page or the tail.
                history = p.get("pageHistory") or []
                index = previous.get("pages", 0)
                if len(history) == current["checkpoint_pages"] and index < len(history):
                    events = {r.get("eventId") or r["id"] for r in items if not r.get("_context")}
                    verified = bool(events) and digest(sorted(events)) == history[index]
            if (can_finish or current["active_listing"]) and verified:
                # The pool writes a public checkpoint only at the verified end.
                # Its last response may be empty. Keep two dates, never the page.
                dates = _observed_dates(eligible, removed, previous.get("observed", []))
                if dates:
                    p["pool"]["observed"] = dates
                if not can_finish and _checkpoint_listing(db, j, p, current, previous, items, next_token):
                    return
            if can_finish and _first_pool_listing(
                db, j, p, uid, variant, items, next_token, p["pool"], previous, verified,
                current, matched=matched, article_sweep=article_sweep,
            ):
                return
        else:
            p["pool"] = pool_transfer.interrupted(previous, j["_poolStage"], False, False)
    else:
        p["mirror"] = {"state": state, "added": added}
    if source_review.current(j) and state in ("profile", "supplement"):
        # An independent list can disprove a blanket denial without closing
        # the original checkpoint. Keep advancing that list while it has pages.
        review = p.pop("publicReview")
        continuing = pool and p.get("pool", {}).get("next")
        delay = 60 if (
            state == "supplement" and not continuing and provider_limit.OFFICIAL in review["denied"]
        ) else 0
        db.execute("""UPDATE jobs SET last_error_code=NULL,run_after=now()+make_interval(secs=>%s)
                      WHERE job_id=%s""", (delay, j["job_id"]))
    # An empty supplement is not proof of an empty account. Preserve the
    # first-read slot for the other reader. A valid second pool page or a
    # confirmed no-posts profile ends the boost even under a narrow policy.
    first_done = state == "supplement" and (
        bool(listed)
        or (pool and (previous.get("pages", 0) > 0 or (
            listing_info.get("verified") and not next_token and p.get("reportedStatuses") == 0
        )))
    )
    if pool and state == "supplement":
        page = p["pool"]
        # A parked pair cannot be paged again before the other reader
        # starts a cursor. Its remaining operation can now be just a profile.
        if page.get("awaitHead") and not current["has_progress"]:
            operation = "profile" if page.get("awaitProfile") else page["route"]
            if source_admission.direct_permits(operation):
                if not page.get("retryAt") and not j["last_error_code"]:
                    j["_issuerReady"] = operation
            elif operation == "profile" and source_registry.source("pool").permits(operation):
                if not page.get("retryAt"):
                    j["_poolContinuation"] = True
            elif (p.get("recent") and not p.get("backlog") and p.get("anchorUserId") == uid
                  and current["state"] == "syncing" and not j.get("last_error_code")):
                # A disabled capability is not a temporary cooldown. Keep
                # the last two pages and stop a permanently unclaimable job.
                db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
                return _park_profile_check(db, j, "source_disabled")
        elif page.get("next") and not page.get("retryAt") and not page.get("matchedOverlap"):
            j["_poolContinuation"] = True
        elif page.get("next") and page.get("retryAt") and not page.get("standby"):
            j["_pageWake"] = monotonic() + max(0, page["retryAt"] - time())
    # The primary still owns the retry budget, timestamps, error and cursor.
    db.execute(
        """UPDATE jobs SET state='ready', lease_owner=NULL,lease_until=NULL,
                    payload=%s,updated_at=now(),attempts=greatest(0,attempts-%s),
                    priority=CASE WHEN priority=%s AND %s THEN 100 ELSE priority END
                  WHERE job_id=%s""",
        (Jsonb(p), int(reviewed is not None), FIRST_CAPTURE, first_done, j["job_id"]),
    )
    if state == "profile":
        j["_listingReady"] = p.get("profileRoute") or capture_plan.initial_listing(current["capture_policy"])


def _save_download(db, job, variant, path):
    primary = variant["source_url"]
    vid = job["media_variant_id"]

    def publish(reason=None):
        def complete(conn):
            release(conn, job, "succeeded")
            if reason:
                conn.execute(
                    """UPDATE jobs SET payload=payload || jsonb_build_object('mediaRecovery',%s::text)
                       WHERE job_id=%s""",
                    (reason, job["job_id"]),
                )

        # Publish the verified replica and settle the job under the same writer
        # lock. A lost commit cannot split the two states.
        publish_file(
            db, vid, path, durable=True, validate_lease=lambda c: fence(c, job), complete_job=complete,
        )

    download(primary, path)
    try:
        publish()
    except VideoValidationError as exc:
        # Never switch on request failures, non-media responses, access denials,
        # unsupported formats, size/safety limits or object-store errors.
        if variant["media_kind"] != "video" or exc.code not in {
            "video_truncated", "video_corrupt", "video_empty", "video_timeline",
        }:
            raise
        with path.open("rb") as file:
            if file.read(8)[4:] != b"ftyp":
                raise
        guard(db)
        fence(db, job)
        alternate = alternate_playlist(db, vid, primary)
        if not alternate:
            raise
        db.commit()
        # Free the invalid bytes but leave the name for NamedTemporaryFile
        # cleanup if the alternate fails before its atomic replacement.
        path.write_bytes(b"")
        try:
            download(alternate, path, expected_scope=video_scope(primary))
        except VideoValidationError:
            raise
        except ValueError as invalid:
            raise VideoValidationError("video_hls_invalid", "Invalid alternate playlist") from invalid
        publish(exc.code)


def _downloadable(v):
    return v and v["source_url"] and v["state"] not in ("verified", "not_selected", "unavailable")


def _edge_download(db, job, variant):
    vid = job["media_variant_id"]

    def check(conn):
        # Queue the two reads in lock order. No write is issued until both
        # the current lease and the exact variant have been checked.
        lease = _lease_check(conn, job)
        current = variant_info(conn, vid)
        if (not lease.fetchone() or not current or current["state"] not in ("queued", "failed", "downloading", "stored")
                or any(current[k] != variant[k] for k in (
                    "source_url", "source_url_observed_at", "response_id", "media_kind", "slot_id",
                ))):
            raise LostLease()

    @contextmanager
    def session():
        with (media_sessions() if db is None else nullcontext()), (
            connect() if db is None else nullcontext(db)
        ) as conn:
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise

    def publish(inspection, write, *, direct=False):
        def complete(conn):
            release(conn, job, "succeeded")
            if direct:
                conn.execute(
                    """UPDATE jobs SET payload=payload || '{"mediaRecovery":"edge_resource_limit"}'::jsonb
                       WHERE job_id=%s""", (job["job_id"],),
                )

        with session() as conn:
            publish_inspected(
                conn, vid, inspection, write, durable=True, validate_lease=check, complete_job=complete,
            )

    with heartbeat(job), edge_media.Client() as client:
        client.allow_channel = client.allow_channel and job["attempts"] == 1
        try:
            staged = client.stage(variant)
            try:
                publish(staged.inspection, staged.publish)
            finally:
                staged.discard()
        except edge_media.EdgeError as exc:
            if (exc.code != "edge_resource_limit" or job["last_error_code"] != exc.code
                    or job["attempts"] < 2 or exc.retry_after):
                raise
            with media_fallback.permit() as allowed:
                if not allowed:
                    raise
                # The job may have changed while waiting for a local slot.
                with session() as conn:
                    check(conn)
                spool = ROOT / ".state" / "spool"
                spool.mkdir(mode=0o700, parents=True, exist_ok=True)
                with tempfile.NamedTemporaryFile(dir=spool, suffix=".part") as temp:
                    path = Path(temp.name)
                    download(variant["source_url"], path)
                    inspection = media._inspect(path, variant["media_kind"])
                    publish(inspection, lambda r: media.put(r, path, inspection[2]), direct=True)


def process(db, j, *, early_profile=False):
    if j["state"] != "leased":
        raise LostLease()
    if j.get("_replyBranch"):
        return reply_branches.run(db, j, capture_replies)
    kind = j["job_type"]
    if kind == "poll_refresh":
        with source_manager.select(j.get("_provider")):
            polls.refresh(db, j)
        return
    if kind in ("timeline", "status", "window"):
        with source_manager.select(j.get("_provider")):
            collect_page(db, j, early_profile=early_profile)
        return
    if kind == "reading_export":
        with heartbeat(j):
            build_export(db, j, validate_lease=lambda: fence(db, j, lock=False))
    elif kind == "gc":
        guard(db)
        fence(db, j)
        if str(j["payload"].get("replica")) != j["dedupe_key"]:
            raise ValueError("Invalid cleanup target")
        collect_replica(db, j["payload"]["replica"])
    elif kind == "download":
        vid = j["media_variant_id"]
        v = variant_info(db, vid)
        if _downloadable(v):
            db.commit()
            if edge_media.configured():
                _edge_download(db, j, v)
                return
            spool = ROOT / ".state" / "spool"
            spool.mkdir(mode=0o700, parents=True, exist_ok=True)
            with (
                heartbeat(j),
                tempfile.NamedTemporaryFile(dir=spool, suffix=".part") as temp,
            ):
                path = Path(temp.name)
                _save_download(db, j, v, path)
            return
        guard(db)
    else:
        raise ValueError("Unsupported job type")
    release(db, j, "succeeded")


def return_pool_lease(db, j, exc):
    """Release only the pool stage. Never move a public cursor or spend a public attempt."""
    p = j["payload"]
    phase = j.get("_poolStage", "status" if j["job_type"] == "status" else "profile")
    status = getattr(exc, "status", None)
    delay = getattr(exc, "retry_after", 0)
    if status in (401, 402, 403, 429) or delay:
        if not getattr(exc, "limit_recorded", False):
            db.execute(
                """INSERT INTO provider_cooldowns VALUES ('fxembed_pool',clock_timestamp()+make_interval(secs=>%s))
                   ON CONFLICT(provider) DO UPDATE SET
                   retry_at=greatest(provider_cooldowns.retry_at,excluded.retry_at)""",
                (delay or (300 if status == 401 else provider_limit.DELAYS[0]),),
            )
        mirror_progress.hold(db, p, provider_limit.POOL)
    if status in (402, 403) or getattr(exc, "code", None) == "pool_restricted":
        # Never interpret a refused query as evidence that the author was suspended.
        release(db, j, "paused", delay=delay or 60, error=f"http_{status}" if status else "pool_restricted")
        return
    if isinstance(exc, provider_limit.Waiting):
        # A shared probe can succeed before its lease expires. Only a local
        # busy signal (no shared gate) needs a deadline on the pool ticket.
        if saved := p.get("pool"):
            saved.pop("holdUntil", None)
        if not exc.shared:
            p.setdefault("pool", {})["retryAt"] = exc.until.timestamp()
    else:
        transient = status == 408 or (status is not None and status >= 500) or isinstance(
            exc, (OSError, urllib3.exceptions.HTTPError)
        )
        p["pool"] = pool_transfer.interrupted(
            p.get("pool", {}), phase, transient, status == 429 or (status != 401 and delay > 0),
        )
        if phase == "listing" and isinstance(exc, SourceError):
            # A transport-level 200 can still fail local checks. Never store
            # upstream text, identities, cursors or the rejected rows here.
            reason = "partial_page" if isinstance(exc, PartialPage) else exc.code
            p["pool"]["issue"] = reason if reason in (
                "invalid_cursor", "invalid_response", "pool_mixed", "timeline_owner_mismatch", "partial_page"
            ) else "listing_unavailable"
        if phase == "status" and isinstance(exc, SourceError):
            # Retain only a fixed category in the existing handoff write. An
            # unusable payload is not evidence that the original post is gone.
            reason = exc.issue or exc.code
            p["pool"]["issue"] = reason if reason in (
                "invalid_cursor", "invalid_response", "invalid_root", "invalid_replies",
                "pool_mixed", "status_unavailable",
            ) else "conversation_unavailable"
        if (phase == "status" and p.get("replyQueue") and status == 404 and not delay
                and not getattr(exc, "pool_blocked", False)):
            p["pool"]["missing"] = True
    handoff.carry_unused(j, exc)
    db.execute(
        """UPDATE jobs SET payload=%s, attempts=greatest(0,attempts-%s),
                  lease_owner=NULL,lease_until=NULL,state='ready',updated_at=clock_timestamp()
           WHERE job_id=%s""",
        (Jsonb(p), int(j["job_type"] == "status"), j["job_id"]),
    )


def handle_failure(db, j, exc):
    if j.get("_replyBranch"):
        reply_branches.finish(db, j, exc)
        return
    guard(db)
    fence(db, j)
    if j["job_type"] == "reading_export" and isinstance(exc, PackError):
        # An ambiguous remote build must not consume the reservation twice.
        release(db, j, "paused", error=exc.code)
        return
    if j["job_type"] == "poll_refresh" and not isinstance(exc, provider_limit.Waiting):
        polls.failed(db, j, exc)
        return
    if j["job_type"] == "download" and isinstance(exc, edge_media.EdgeError) and exc.code == "edge_daily_limit":
        # Share the reset across all processes without losing any retry budget.
        db.execute(
            """WITH pause AS (
                   INSERT INTO provider_cooldowns VALUES ('cf_ingest',clock_timestamp()+make_interval(secs=>%s))
                   ON CONFLICT(provider) DO UPDATE SET retry_at=greatest(provider_cooldowns.retry_at,excluded.retry_at)
                   RETURNING retry_at)
               UPDATE jobs SET state='ready',lease_owner=NULL,lease_until=NULL,attempts=greatest(0,attempts-1),
                   run_after=pause.retry_at,last_error_code='edge_daily_limit',updated_at=clock_timestamp()
               FROM pause WHERE job_id=%s""",
            (exc.retry_after, j["job_id"]),
        )
        return
    # A provider-wide quota is already gated durably. Return the lease
    # exactly as for a request blocked at admission. Preserve explicit waits,
    # refusals and any source's own cursor rather than conflating them.
    if (
        j["job_type"] in ("timeline", "status") and j["payload"].get("source") == "fxembed"
        and getattr(exc, "provider_until", None) and getattr(exc, "limit_recorded", False)
    ):
        exc = provider_limit.Waiting(exc.provider_until, exc.provider, shared=True)
    if j.get("_poolTried"):
        j["payload"].setdefault("pool", {})[j["_poolTried"]] = True
        persist_pool_attempt(db, j)
    # A lock recorded while a request was in flight must also win on the
    # failure path, before a new lease is offered to another provider.
    if (
        j["job_type"] == "status"
        and not getattr(exc, "retry_after", 0)
        and getattr(exc, "status", None) != 429
        and mirror_progress.private_post(db, j["payload"])
    ):
        release(db, j, "paused", error=mirror_progress.post_stop_reason(j["payload"]))
        return
    if j["job_type"] == "status" and reply_queue.missing(db, j, exc, release):
        return
    if (j.get("_profileCheck") and not isinstance(exc, (provider_limit.Waiting, route_health.Cooling))
            and not getattr(exc, "retry_after", 0) and getattr(exc, "status", None) not in (401, 402, 403, 429)
            and getattr(exc, "code", None) not in ("profile_protected", "profile_login_required",
                                                   "profile_restricted", "profile_suspended")):
        # A supplemental reader has no independent retry budget for a
        # parked listing. Never reissue an already consumed profile turn.
        status = getattr(exc, "status", None)
        error = f"http_{status}" if status else getattr(exc, "code", None) or type(exc).__name__
        return _park_profile_check(db, j, error)
    if source_review.review_failure(db, j, exc, release):
        return
    if (
        isinstance(exc, UpstreamError) and exc.status == 403
        and j["payload"].get("source") == "fxembed"
        and not getattr(exc, "generic_forbidden", False)
        and getattr(exc, "pool_blocked", False)
    ):
        # Preserve a structured refusal separately from legacy generic 403s.
        # A dashboard promotion must never turn it into an alternate-source probe.
        db.execute(
            "UPDATE jobs SET payload=payload||jsonb_build_object('sourceRefused',true) WHERE job_id=%s",
            (j["job_id"],),
        )
    handoff.record(db, j, exc)
    if j.get("_poolLease") and isinstance(
        exc, (provider_limit.Waiting, UpstreamError, SourceError, OSError, urllib3.exceptions.HTTPError)
    ) and getattr(exc, "code", None) not in {
        "profile_protected", "profile_login_required", "profile_restricted",
        "post_protected", "post_login_required", "post_restricted",
        "root_author_mismatch", "profile_suspended",
    }:
        return return_pool_lease(db, j, exc)
    if isinstance(exc, provider_limit.Waiting) and exc.previous is not None:
        # A local 5xx followed by a blocked probe is not a target-wide wait.
        # The blocked source has its own durable gate; keep the real error.
        exc = exc.previous
        handoff.record(db, j, exc)
    if isinstance(exc, provider_limit.Waiting):
        # No page was requested. Keep the previous error and all checkpoints,
        # and refund exactly the attempt taken by the primary lease.
        if handoff.carry_unused(j, exc):
            db.execute("UPDATE jobs SET payload=payload||%s WHERE job_id=%s",
                       (Jsonb({"publicHandoff": j["payload"]["publicHandoff"]}), j["job_id"]))
        until = None if exc.shared or j.get("_mirrorLease") or exc.provider == "fxembed_mirror" else exc.until
        if (
            until and j["payload"].get("source") == "fxembed"
            and (secondary_origin() or pool_client.enabled() or source_registry.peers())
            and db.execute(
                "SELECT 1 FROM provider_cooldowns WHERE provider=%s AND retry_at>clock_timestamp()",
                (exc.provider,),
            ).fetchone()
        ):
            # The source-specific admission gate is already durable. Copying
            # its delay onto the whole job would block the healthy readers.
            until = None
        db.execute(
            """UPDATE jobs SET state='ready',lease_owner=NULL,lease_until=NULL,
               attempts=greatest(attempts-%s,0),run_after=greatest(run_after,%s),
               updated_at=clock_timestamp() WHERE job_id=%s""",
            (int(not j.get("_mirrorLease")), until, j["job_id"]),
        )
        return
    if isinstance(exc, route_health.Cooling):
        # Fixed routes are already gated by timeline_health at claim time.
        # Copying its temporary probe lease into run_after would outlive a
        # successful probe. A mirror-only wait must not block the primary.
        # Only an unpinned head needs a deadline after all alternatives cooled.
        mirror = bool(j.get("_mirrorLease"))
        until = None if mirror or j["payload"].get("profileRoute") else exc.until
        db.execute(
            """UPDATE jobs SET state='ready',lease_owner=NULL,lease_until=NULL,
               attempts=greatest(attempts-%s,0),run_after=greatest(run_after,%s),
               last_error_code=coalesce(last_error_code,'route_cooling'),updated_at=clock_timestamp()
               WHERE job_id=%s""",
            (int(not mirror), until, j["job_id"]),
        )
        return
    if j["job_type"] in ("timeline", "status"):
        if (
            isinstance(exc, SourceError)
            and exc.code == "profile_suspended"
            and (
                getattr(exc, "verified_handle", None) != j["payload"].get("handle")
                or not getattr(exc, "remote_uid", None)
            )
        ):
            exc = SourceError("Unverified suspension", "profile_unconfirmed")
        reviewed = getattr(exc, "reviewed_owner", None) if j["job_type"] == "timeline" else None
        if reviewed and not account_review.permitted(db, *reviewed, lock=True):
            # The current target can have been replaced during the HTTP read.
            release(db, j, "paused", error="profile_mismatch", update_target=False)
            return
        record_failure(db, j, exc)
        if j["job_type"] == "timeline" and getattr(exc, "code", None) == "profile_suspended":
            db.execute("""UPDATE jobs SET payload=payload||jsonb_build_object('userId',%s::text)
                          WHERE job_id=%s AND NOT payload ?| ARRAY['userId','anchorUserId']""",
                       (exc.remote_uid, j["job_id"]))
            release(db, j, "paused", error="profile_suspended")
            pending.stop_target(db, j["payload"]["handle"], exc.remote_uid)
            pending.retire(db)
            return
        if reviewed:
            name, uid = reviewed
            account_review.park(db, j, name, uid, exc.code)
            release(db, j, "paused", error=exc.code)
            if j.get("last_error_code") == "profile_suspected" and j["payload"].get("reviewParked"):
                account_review.confirm_suspension(db, name, uid, job_id=j["job_id"])
            return
    status = exc.status if isinstance(exc, UpstreamError) else None
    error = (
        f"http_{status}" if status else exc.code if isinstance(exc, (SourceError, VideoValidationError, edge_media.EdgeError))
        else type(exc).__name__
    )
    if j["job_type"] == "download" and j["media_variant_id"]:
        # Match _downloadable: a late failure must not reactivate a withdrawn
        # variant or overwrite a replica completed while the request was in flight.
        changed = db.execute(
            """UPDATE media_variants SET state='failed',last_error_code=%s
               WHERE variant_id=%s AND state NOT IN ('verified','not_selected','unavailable')
               RETURNING variant_id""",
            (error, j["media_variant_id"]),
        ).fetchone()
        if not changed:
            release(db, j, "succeeded")
            return
    saved_status = False
    if j["job_type"] == "status" and j["payload"].get("source") == "fxembed":
        p = j["payload"]
        scope = p.get("scope", str(j["job_id"])) + ":fxembed"
        saved_status = db.execute(
            """INSERT INTO source_progress(scope,provider,target,mode,state,reply_state)
               VALUES (%s,'fxembed',%s,'status',%s,'unavailable')
               ON CONFLICT (scope) DO UPDATE SET state=excluded.state,updated_at=now(),
               reply_state=CASE WHEN source_progress.endpoint IS NULL THEN 'unavailable' ELSE 'partial' END
               RETURNING endpoint IS NOT NULL AS saved""",
            (scope, p["id"], error),
        ).fetchone()["saved"]
        if error == "root_author_mismatch" and p.get("replyQueue"):
            db.execute("""UPDATE source_progress SET reply_state='visible_only'
                        WHERE scope=%s AND cursor IS NULL""", (scope,))
            release(db, j, "paused", error=error)
            return
    explicit_wait = getattr(exc, "retry_after", 0)
    delay = explicit_wait or min(3600, 15 * 2 ** min(j["attempts"], 8))
    provider = source_manager.provider_for(j, exc)
    if (
        (status == 429 or getattr(exc, "retry_after", 0))
        and j["payload"].get("source")
        and not getattr(exc, "limit_recorded", False)
    ):
        db.execute(
            """INSERT INTO provider_cooldowns VALUES (%s,clock_timestamp()+make_interval(secs=>%s))
               ON CONFLICT(provider) DO UPDATE SET retry_at=greatest(provider_cooldowns.retry_at,excluded.retry_at)""",
            (provider, delay),
        )
    if explicit_wait or status == 429:
        mirror_progress.hold(db, j["payload"], provider)
    p = j["payload"]
    timeline = j["job_type"] == "timeline" and p.get("source") == "fxembed"
    exhausted = j["attempts"] >= j["max_attempts"]
    if (timeline and error == "profile_unconfirmed" and not p.get("reviewParked")
            and not exhausted and j["attempts"] <= 3):
        # Guest lookups sometimes omit the UID and return it on a later
        # attempt. Do not infer a suspension or unlock a private query.
        delay = max(delay, (900, 3600, 21600)[max(0, j["attempts"] - 1)] + j["job_id"] % 60)
        release(db, j, "ready", delay, error)
        return
    transient = bool(status and (500 <= status < 600 or status == 408)) or (
        not status and can_try_alternative(exc)
    )
    if timeline and p.get("reviewParked") and (transient or status == 429):
        # A failed profile check says nothing about other timeline routes.
        # Keep the existing evidence and cooldown without fanning out into
        # history sweeps or a fresh retry budget.
        release(db, j, "paused", delay, j.get("last_error_code") or error)
        return
    if (
        not explicit_wait
        and (transient or status == 429)
        and p.get("source") == "fxembed"
        and j["job_type"] in ("timeline", "status")
        and j["attempts"] >= 5
    ):
        # Apply long per-page backoff only to failures without a provider hint.
        delay = max(delay, 900 * 2 ** min(j["attempts"] - 5, 5) + j["job_id"] % 60)
    if timeline and transient and (p.get("anchorUserId") or p.get("userId")):
        if j["attempts"] >= 2 and not explicit_wait:
            schedule_sweeps(db, j, p)
        if (exhausted or (j["attempts"] == 5 and not explicit_wait)) and not p.get("recoveryRoute"):
            scope = p.get("scope", str(j["job_id"])) + ":fxembed"
            # No saved page or cursor means the failed request is itself the
            # head. Detaching it would give every periodic check a fresh budget.
            if db.execute(
                """UPDATE source_progress SET state='partial_scan',updated_at=now()
                   WHERE scope=%s AND (pages>0 OR cursor IS NOT NULL) RETURNING scope""",
                (scope,),
            ).fetchone():
                defer_history(db, j, p, error, retry=not exhausted, delay=delay, reset=False)
                return
    # A media CDN can briefly serve 404 while the post and its original file
    # are still available. Give only the first download one delayed recheck
    # on the same URL. Do not hold a lease, reset attempts or widen access.
    if j["job_type"] == "download" and (
        status == 404 or (isinstance(exc, edge_media.EdgeError) and error == "edge_upstream_404")
    ):
        recheck = j["attempts"] == 1 and not exhausted and j.get("last_error_code") not in (
            "http_404", "edge_upstream_404",
        )
        if recheck:
            delay = max(delay, 300 + j["job_id"] % 60)
        release(db, j, "ready" if recheck else "paused", delay, error)
    elif status in (401, 402, 403, 404, 410, 429) or (
        isinstance(exc, (ValueError, KeyError)) and not getattr(exc, "retryable", False)
    ):
        release(db, j, "paused", delay, error)
    elif (
        status
        and status >= 500
        and not saved_status
        and not j["payload"].get("replyQueue")
        and not j["payload"].get("replyRechecks")
        and not j["payload"].get("anchorPostId")
        and not j["payload"].get("anchorUserId")
        and not j["payload"].get("userId")
        and not getattr(exc, "retry_after", 0)
        and j["attempts"] >= 2
        and j["job_type"] in ("timeline", "status")
        and j["payload"].get("source") == "fxembed"
        and os.getenv("TWITTERAPI_IO_KEY")
        and os.getenv("ARCHIVE_ENABLE_PAID_FALLBACK") == "1"
        and source_registry.permits_fallback(j["job_type"])
        and not any(flag in j["payload"] for flag in ("privateUid", "requiresLogin", "loginRequired"))
    ):
        p = {**j["payload"], "source": "twitterapi"}
        db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
        release(db, j, "ready", delay, "provider_fallback", True)
    else:
        release(
            db,
            j,
            "dead_letter" if j["attempts"] >= j["max_attempts"] else "ready",
            delay,
            error,
        )
    if (
        timeline
        and exhausted
        and j["max_attempts"] == 12
        and not p.get("backlog")
        and (transient or status == 429)
    ):
        # A first profile lookup may fail before we have a stable user ID.
        # Leave the exhausted job for inspection and try again next sync.
        db.execute(
            """UPDATE targets SET state='waiting',next_sync=now()+make_interval(secs=>%s)
               WHERE handle=%s AND state IN ('paused','dead_letter')""",
            (max(delay, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))), p["handle"]),
        )


class InterruptedLease(OperationalError):
    def __init__(self, job, failure):
        super().__init__("Lost database connection while holding a job")
        self.job = job
        self.failure = failure


def recover_lease(job, failure):
    """A lost commit acknowledgement may mean the original transaction succeeded."""
    with connect() as db:
        if failure is not None:
            try:
                handle_failure(db, job, failure)
            except LostLease:
                pass
            return
        if job.get("_replyBranch"):
            reply_branches.finish(db, job, OSError())
            return
        # Return only the lease we still own. Leave durable checkpoints, provider
        # errors, download state and any newer worker's token untouched.
        db.execute(
            """UPDATE jobs SET state='ready',lease_owner=NULL,lease_until=NULL,
                 attempts=greatest(attempts-%s,0),updated_at=now()
               WHERE job_id=%s AND state='leased' AND lease_token=%s AND lease_owner=%s
                 AND lease_until>clock_timestamp()""",
            (int(not (job.get("_mirrorLease") or (job.get("_poolLease") and job["job_type"] == "timeline"))),
             job["job_id"], job["lease_token"], job["lease_owner"]),
        )


_maintenance_lock = threading.Lock()
_next_maintenance = 0.0
_next_schedule = 0.0
_pool_idle_until = 0.0
_pool_idle_generation = None
_pool_commits = 0
_source_idle = None
_source_commits = 0
_pool_claim = threading.Condition()
_pool_waiters = []
_pending_claims = threading.Condition(_maintenance_lock)
_source_waiters = {}
_source_claims = threading.BoundedSemaphore(2)
_shared_source_claim = threading.Lock()
# Count turns independently for each provider. A preferred turn still
# picks ordinary work when no article list is currently readable.
_official_turns = cycle((True, False, False))
_pool_turns = cycle((True, False, False))


def _pool_page_committed():
    """The returning reader can refill immediately, without waking every lane."""
    global _pool_idle_until, _pool_commits
    with _pool_claim:
        _pool_commits += 1
        _pool_idle_until = 0.0


def _deadline_due(lane):
    """Invalidate a negative scan even if that scan is still in flight."""
    global _source_idle, _source_commits
    if lane == "pool":
        _pool_page_committed()
    elif lane in ("source", "archive", "all"):
        with _maintenance_lock:
            _source_commits += 1
            _source_idle = None


def _listing_ready(lane, operation, *, direct_only=False):
    """A verified owner or parked proof can change the eligible readers.

    Invalidate the returning reader's cached miss or signal one compatible
    lane. Nothing is assigned here: the next claim must recheck all gates.
    """
    direct = source_admission.direct_permits(operation)
    pool = not direct_only and pool_client.enabled() and pool_client.listing_allowed(operation)
    if lane == "pool" and pool:
        _pool_page_committed()
    elif lane in ("source", "archive", "all") and direct:
        _deadline_due(lane)
    elif direct or pool:
        queue_wakeup.after("source" if direct else "pool", 0)


def _deliver_claims(waiters, batch, error, *, pool=False):
    """Publish a committed wave once. An ambiguous commit needs one recovery per lease."""
    for i, waiting in enumerate(waiters):
        job = batch[i] if i < len(batch) else None
        if pool and job:
            job["_poolLease"] = True
        if job and isinstance(error, OperationalError):
            waiting.set_exception(InterruptedLease(job, None))
        elif error:
            waiting.set_exception(error)
        else:
            waiting.set_result(job)


def _take_pool_job(stopped):
    """Only idle workers request leases. Deliver them after commit, never prefetch."""
    global _pool_idle_until, _pool_idle_generation
    ticket = Future()
    with _pool_claim:
        if stopped.is_set() or (
            monotonic() < _pool_idle_until and _pool_idle_generation == queue_wakeup.generation()
        ):
            return None
        _pool_waiters.append(ticket)
        _pool_claim.notify_all()
        _pool_claim.wait_for(lambda: ticket.done() or _pool_waiters[0] is ticket)
        if ticket.done():
            return ticket.result()

    count = 0
    batch = []
    error = None
    try:
        # Capacity lookup and checkout can both fail. The leader must
        # publish either failure to its whole group and release the queue.
        with _pool_claim:
            capacity = queue_wakeup.pool_capacity(pool_workers())
            _pool_claim.wait_for(lambda: len(_pool_waiters) >= capacity or stopped.is_set(), 0.025)
        if not stopped.is_set():
            with connect() as db:
                with _pool_claim:
                    count = min(capacity, len(_pool_waiters))
                    generation = queue_wakeup.generation()
                    revision = _pool_commits
                if not stopped.is_set():
                    with db.pipeline() if Pipeline.is_supported() else nullcontext():
                        bound_queue_transaction(db)
                        batch = claim(db, lane="pool", pool_slots=count, prefer_articles=next(_pool_turns)) or []
                    if stopped.is_set():
                        db.rollback()
                        batch = []
    except BaseException as exc:
        error = exc

    with _pool_claim:
        if error or stopped.is_set():
            # Checkout itself may have failed. Wake everyone instead of
            # making each remaining waiter repeat the same timeout.
            count = len(_pool_waiters)
        elif not batch and generation == queue_wakeup.generation() and revision == _pool_commits:
            # Waiters joining after a concurrent commit need their own scan.
            _pool_idle_generation = generation
            _pool_idle_until = monotonic() + 2.5
            count = len(_pool_waiters)
        _deliver_claims(_pool_waiters[:count], batch, error, pool=True)
        del _pool_waiters[:count]
        _pool_claim.notify_all()
    return ticket.result()


@contextmanager
def _schedule_slot(lane, stopped):
    """Coalesce due scans across background readers until their transaction exits."""
    global _next_schedule
    if lane not in ("source", "archive") or stopped is None:
        yield True
        return
    with _maintenance_lock:
        due = _next_schedule is not None and monotonic() >= _next_schedule
        if due:
            _next_schedule = None  # In progress. Do not hold the lock during SQL.
    if not due:
        yield False
        return
    deadline = 0.0
    try:
        # A direct submission is already in jobs. Claim it before running
        # another scan. Leave the scan due for the next free worker.
        if queue_wakeup.claim_first():
            yield False
            return
        yield True
        # The connection context has committed. A stop may have rolled the
        # transaction back, so let a replacement reader retry immediately.
        if not stopped.is_set():
            deadline = monotonic() + 0.5
    finally:
        with _maintenance_lock:
            _next_schedule = deadline


def _maintenance_due():
    """Share housekeeping across service lanes. A failed sweep retries next interval."""
    global _next_maintenance
    with _maintenance_lock:
        now = monotonic()
        if now < _next_maintenance:
            return False
        _next_maintenance = now + 10
        return True


def _take_job(lane, stopped, edge, allow_recovery):
    if stopped is None or lane not in ("pool", "source", "archive"):
        return _claim_job(lane, stopped, edge, allow_recovery)
    with queue_wakeup.available(lane) as previous:
        if lane == "pool":
            job, variant = _take_pool_job(stopped), None
        elif source_workers() == 1:
            job, variant = _claim_job(lane, stopped, edge, allow_recovery)
        else:
            job, variant = _take_official_job(lane, stopped, edge, allow_recovery)
        if not job or job.get("priority") != FIRST_CAPTURE:
            queue_wakeup.exhausted(previous)
        return job, variant


def _source_checkout_slot(stopped):
    # After a miss, one reader can confirm an idle queue for the group.
    # A fresh submission still uses both checkout slots (except a small
    # shared wave). Do not hold the condition while waiting on PostgreSQL.
    with _maintenance_lock:
        previous = _source_idle
    quiet = previous and previous[:2] == (stopped, queue_wakeup.generation())
    return _shared_source_claim if quiet or queue_wakeup.sharing() else nullcontext()


def _take_source_wave(stopped, allow_recovery):
    """Combine only contended direct checkouts. Never wait to fill a wave."""
    global _source_idle
    ticket = Future()
    with _pending_claims:
        _source_waiters[ticket] = stopped
        _pending_claims.notify_all()

    with _source_claims, _source_checkout_slot(stopped):
        generation = queue_wakeup.generation()
        with _pending_claims:
            if _source_waiters.pop(ticket, None) is None:
                # Another live claimant is responsible for this ticket.
                group = []
            elif stopped.is_set() or (_source_idle and _source_idle[:2] == (stopped, generation)
                                      and monotonic() < _source_idle[2]):
                return None, None
            else:
                revision = _source_commits
                # Keep a single miss brief while a burst drains. A second
                # miss can cover staggered polls up to the usual 3s tick.
                cold = _source_idle and _source_idle[:2] == (stopped, generation)
                group = [ticket]
                limit = queue_wakeup.direct_capacity(source_admission.MAX_DIRECT_BATCH)
                if len(_source_waiters) >= 2 and limit > 1:
                    # Do not join threads from an old shutdown generation.
                    more = [t for t, stop in _source_waiters.items() if stop is stopped][:limit - 1]
                    for other in more:
                        del _source_waiters[other]
                    group.extend(more)
        if group:
            rows = []
            error = None
            try:
                if len(group) == 1:
                    job, _ = _claim_job("source", stopped, False, allow_recovery)
                    if job:
                        rows.append(job)
                else:
                    _claim_job("source", stopped, False, allow_recovery, wave=(len(group), rows))
                if rows:
                    # An empty result from the other checkout can arrive
                    # late. It must not park this reader's next refill.
                    _deadline_due("source")
                elif not stopped.is_set():
                    with _maintenance_lock:
                        if revision == _source_commits:
                            _source_idle = (stopped, generation, monotonic() + (2.5 if cold else 0.5))
            except BaseException as exc:
                error = exc
            _deliver_claims(group, rows, error)
    # A follower must release its checkout slot before awaiting its leader.
    return ticket.result(), None


def _take_official_job(lane, stopped, edge, allow_recovery):
    if lane == "source" and not edge:
        return _take_source_wave(stopped, allow_recovery)
    # Archive lanes may also own local downloads. Never share their result
    # with a source-only reader or cache it as a source miss.
    with _source_claims, _shared_source_claim if queue_wakeup.sharing() else nullcontext():
        if stopped.is_set():
            return None, None
        return _claim_job(lane, stopped, edge, allow_recovery)


def _claim_job(lane, stopped, edge, allow_recovery, *, wave=None):
    job = variant = dispatched = None
    timers = []
    share = stopped is not None and lane in ("source", "archive") and pool_client.enabled()
    try:
        with (
            media_sessions() if edge else nullcontext(),
            _schedule_slot(lane, stopped) as scan,
            connect() as db,
        ):
            # Keep the writer lock for a pipelined claim only, never for I/O.
            with db.pipeline() if Pipeline.is_supported() else nullcontext():
                bound_queue_transaction(db)
                if scan and lane in ("all", "archive", "source"):
                    maintenance = lane == "all" or _maintenance_due()
                    dispatched = schedule(db, maintenance=maintenance, timers=timers if share else None)
                    if maintenance:
                        reap_uploads(db)
                        reap_exports(db)
                if stopped is not None and stopped.is_set():
                    return None, None
                prefer_articles = False
                if stopped is not None and lane in ("source", "archive"):
                    prefer_articles = next(_official_turns)
                if wave is not None:
                    size, rows = wave
                    rows.extend(claim(db, lane=lane, shared_claim=not scan, prefer_articles=prefer_articles,
                                      share_timers=share, source_slots=size) or ())
                else:
                    job = claim(db, lane=lane, allow_recovery=allow_recovery,
                                shared_claim=not scan, prefer_articles=prefer_articles,
                                share_timers=share)
                if edge and job:
                    variant = variant_info(db, job["media_variant_id"])
            if job and lane == "pool":
                job["_poolLease"] = True
            if job and lane == "mirror" and job["job_type"] == "timeline":
                job["_mirrorLease"] = True
            if stopped is not None and stopped.is_set():
                # The stop may have arrived while the claim was waiting on a lock.
                db.rollback()
                if wave is not None:
                    rows.clear()
                return None, None
    except OperationalError as exc:
        if job:
            raise InterruptedLease(job, None) from exc
        raise
    # Only a committed batch can invalidate the other readers' cached miss.
    # Read pipeline results here so admission adds no SQL round-trip.
    if stopped is not None and (timers or (dispatched is not None and dispatched.rowcount > 0)):
        queue_wakeup.notify(first_read=False)
    return job, variant


@contextmanager
def _page_pipeline(db):
    with page_writes.page(db), db.pipeline() if Pipeline.is_supported() else nullcontext():
        bound_queue_transaction(db)
        yield
        # Include COMMIT with the pending writes. Otherwise the archive-wide
        # transaction lock stays held for another network round trip. This
        # runs only after all page contexts (including pool_scope) succeed.
        db.commit()


def _report_internal_error(job_id, exc):
    # Log code locations, never exception messages, request arguments,
    # filenames, credentials or locals. Upstream failures have their own metrics.
    if type(exc) not in (TypeError, KeyError, IndexError, AttributeError, AssertionError, UnboundLocalError):
        return
    sites = []
    tb = exc.__traceback__
    while tb is not None:
        module = tb.tb_frame.f_globals.get("__name__")
        if isinstance(module, str) and module.startswith("worker.") and module[7:].isidentifier():
            sites.append(f"{module}:{tb.tb_lineno}")
        tb = tb.tb_next
    if sites and type(job_id) is int:
        logging.getLogger(__name__).warning("Job %d %s at %s", job_id, type(exc).__name__, " > ".join(sites[-6:]))


def tick(*, lane="all", stopped=None, window=None, allow_recovery=True):
    job = failure = None
    started = job_lease.clock()
    edge = lane == "download" and edge_media.configured()
    try:
        job, variant = _take_job(lane, stopped, edge, allow_recovery)
        if not job:
            if lane in ("mirror", "source", "pool", "archive", "all"):
                queue_metrics.flush()
            return False
        try:
            if _downloadable(variant):
                if window and job["last_error_code"] == "edge_resource_limit":
                    # Restore a probe if this retry took the last idle slot.
                    window.recovery_started()
                _edge_download(None, job, variant)
            else:
                with (
                    queue_metrics.track(job),
                    connect() as db,
                    _page_pipeline(db) if job.get("job_type") in ("timeline", "status") else nullcontext(),
                    route_health.monitor(),
                    provider_limit.monitor(job, started=started),
                    pool_scope(job, db),
                ):
                    if job.get("_replyBranch"):
                        process(db, job)
                    elif job.get("_poolLease") and job["job_type"] == "timeline":
                        process_mirror(db, job, pool=True)
                    elif job.get("_mirrorLease"):
                        process_mirror(db, job)
                    elif (not job.get("_pageLease") and job.get("job_type") in ("timeline", "status")
                          and secondary_origin()):
                        with heartbeat(job):
                            process(db, job, early_profile=True)
                    else:
                        process(db, job, early_profile=True)
        except (LostLease, OperationalError):
            raise
        except Exception as exc:
            _report_internal_error(job.get("job_id"), exc)
            if window and isinstance(exc, edge_media.EdgeError) and exc.retryable:
                if exc.code == "edge_resource_limit" and not exc.retry_after:
                    window.resource_limit()
                else:
                    window.pressure(exc.retry_after or (5 if exc.code in ("edge_busy", "edge_upstream_429") else 1))
            # If persisting a real failure disconnects, retry its fenced write
            # after reconnecting (including any provider Retry-After).
            failure = exc
            with connect() as db, _page_pipeline(db) if job.get("job_type") in ("timeline", "status") else nullcontext():
                handle_failure(db, job, exc)
        else:
            if "_listingReady" in job and stopped is not None:
                _listing_ready(lane, job["_listingReady"])
            elif "_issuerReady" in job and stopped is not None:
                _listing_ready(lane, job["_issuerReady"], direct_only=True)
            if "_pageWake" in job and stopped is not None:
                queue_wakeup.after(lane, max(0, job["_pageWake"] - monotonic()))
            if job.get("_poolContinuation"):
                _pool_page_committed()
            if window:
                window.completed()
    except LostLease:
        pass
    except OperationalError as exc:
        if job:
            raise InterruptedLease(job, failure) from exc
        raise
    return True


def persist_pool_attempt(db, job):
    # The job may have saved a different cursor, ranking or profile in this
    # transaction. Merge only the stage bit, guarded by the original lease.
    stage = job.get("_poolTried")
    if stage:
        db.execute(
            """UPDATE jobs SET payload=payload || jsonb_build_object(
                   'pool', coalesce(payload->'pool','{}'::jsonb) || %s::jsonb)
               WHERE job_id=%s AND lease_token=%s""",
            (Jsonb({stage: True}), job["job_id"], job["lease_token"]),
        )


@contextmanager
def pool_scope(job, db=None):
    def attempted(path):
        job["_poolTried"] = (
            "status" if job["job_type"] == "status" else
            "listing" if path.endswith(("/media", "/statuses", "/articles")) else "profile"
        )

    if job.get("_poolLease"):
        with sources.pool_primary():
            yield
    elif job.get("payload", {}).get("pool") or source_review.current(job):
        with sources.pool_already_tried():
            yield
    elif job.get("job_type") in ("timeline", "status") and pool_client.enabled():
        with sources.track_pool_attempts(attempted):
            yield
        if db is not None:
            persist_pool_attempt(db, job)
    else:
        yield


def run_queue(lane, stopped):
    if lane == "download":
        with media_connections():
            return _run_queue(lane, stopped)
    if lane in ("archive", "all"):
        with public_client(), media_connections():
            return _run_queue(lane, stopped)
    if lane in ("pool", "mirror", "source"):
        with public_client():
            return _run_queue(lane, stopped)
    return _run_queue(lane, stopped)


@lru_cache(maxsize=1)
def _download_window(count):
    return DownloadWindow(count)


def _run_queue(lane, stopped):
    # A database outage affects this lane's next poll, never the API or peers.
    delay = 1
    next_export_cleanup = 0
    public_lane = lane in ("source", "archive", "pool", "mirror", "all")
    pending = None
    window = _download_window(lane_count()) if lane == "download" and edge_media.configured() else None
    try:
        while not stopped.is_set():
            supervisor.pulse()
            if public_lane:
                generation = queue_wakeup.generation()
            if lane in ("download", "archive", "all"):
                edge_media.expire_channel()
            try:
                if lane in ("export", "all") and not pending and monotonic() >= next_export_cleanup:
                    next_export_cleanup = monotonic() + 60
                    reap_export_objects()
                    with connect() as db:
                        personal_imports.expire_uploads(db)
                if pending:
                    recover_lease(*pending)
                    pending = None
                elif window:
                    if not window.enter():
                        stopped.wait(0.25)
                        continue
                    try:
                        with window.retry_slot(media_fallback.limit()) as allowed:
                            busy = tick(lane=lane, stopped=stopped, window=window, allow_recovery=allowed)
                        if not busy:
                            window.idle()
                    except OperationalError:
                        window.pressure()
                        raise
                    finally:
                        window.leave()
                elif not tick(lane=lane, stopped=stopped):
                    if lane == "export":
                        wait_for_export(stopped)
                    elif public_lane:
                        timeout = max(0.5, _pool_idle_until - monotonic()) if lane == "pool" else 3
                        with queue_wakeup.available(lane) if lane in ("source", "archive", "pool") else nullcontext():
                            if queue_wakeup.wait(generation, stopped, timeout, lane=lane):
                                _deadline_due(lane)
                    else:
                        stopped.wait(3)
                delay = 1
            except OperationalError as exc:
                if isinstance(exc, InterruptedLease):
                    pending = (exc.job, exc.failure)
                logging.getLogger(__name__).warning(
                    "Database unavailable for %s queue. Retrying in %ds.", lane, delay
                )
                stopped.wait(delay)
                delay = min(30, delay * 2)
    finally:
        stopped.set()
        if public_lane:
            queue_metrics.flush(force=True)


def queue_lanes():
    count = lane_count()
    sources = ["source"] * source_workers()
    if not count:
        # Keep exactly one download-capable lane when media workers are off.
        sources[0] = "archive"
    return (
        sources
        + ["export"]
        + ["download"] * count
        + (["mirror"] if secondary_origin() else [])
        + (["pool"] * pool_workers() if pool_client.enabled() else [])
    )


def main():
    from .backup import recover_exclusions

    shutdown = False

    def request_shutdown(*_):
        nonlocal shutdown
        shutdown = True

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, request_shutdown)
    migrate()
    recover_exclusions()
    if shutdown:
        return

    # The standalone entry point needs the same drain guarantee as worker.dev.
    # Finish leased downloads and ZIPs before the process can exit.
    stopped = threading.Event()
    workers = []
    try:
        for lane in queue_lanes():
            worker = threading.Thread(target=run_queue, args=(lane, stopped), name=lane)
            worker.start()
            workers.append(worker)
        while not shutdown and not stopped.wait(0.2):
            pass
        if not shutdown:
            raise RuntimeError("Archive queue stopped unexpectedly")
    finally:
        stopped.set()
        for worker in workers:
            worker.join()


if __name__ == "__main__":
    main()

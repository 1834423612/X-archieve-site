"""Promote public queue work for one lease without running network I/O in the API."""

import re

from psycopg import sql

from . import (
    bulk_retry,
    handoff,
    pending,
    pool_client,
    private_targets,
    public_sources,
    retry_scope,
    source_admission,
)
from .ingest import guard
from .sources import secondary_origin

# Mirror the dashboard's pre-pagination predicates. The client can name a
# category, never supply a provider, privilege, cursor, or arbitrary list.
_FILTERS = {
    "active": "state='ready'",
    "queued": "state='ready' AND NOT retry",
    "retry": "state='ready' AND retry",
    "paused": "state IN ('paused','dead_letter')",
    "partial": "state='succeeded' AND partial AND recency=1",
}

_MATCHES = sql.SQL("""
    WITH listed AS (
        SELECT j.job_id,j.state,j.last_error_code, t.scope, j.payload ? 'forceNext' AS promoted,
            (j.last_error_code IS NOT NULL AND j.attempts>0
             AND j.last_error_code NOT IN ('page_budget','route_cooling') AND NOT coalesce(
                 %s AND t.mode='timeline' AND j.payload->'pool' ? 'next'
                 AND j.payload->'pool'->>'route'=coalesce(j.payload->>'profileRoute','replies')
                 AND CASE WHEN j.payload->'pool'->>'holdUntil' ~ '^[0-9]{{1,12}}$'
                          THEN (j.payload->'pool'->>'holdUntil')::bigint>extract(epoch FROM now())
                          ELSE false END
                 AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider='fxembed_pool' AND retry_at>now())
                 AND j.last_error_code IS DISTINCT FROM 'http_403',false)) AS retry,
            ({coverage}) AS partial,
            row_number() OVER (PARTITION BY t.mode,t.target,
                CASE WHEN j.payload->>'backlog'='true' THEN t.job_id END ORDER BY t.job_id DESC) AS recency
        FROM collection_tasks t JOIN jobs j USING(job_id) LEFT JOIN source_progress p ON p.scope=t.scope
        {checks}
        WHERE t.provider='fxembed' AND t.mode IN ('timeline','status')
          AND t.last_error_code IS DISTINCT FROM 'merged_sweep'
          AND NOT ({superseded})
          AND NOT t.job_id=ANY(%s::bigint[])
          AND NOT (t.mode='timeline' AND lower(t.target)=ANY(%s::text[]))
          AND NOT (t.mode='status' AND EXISTS (SELECT FROM exclusions e WHERE e.post_id=t.target))
    )
    SELECT job_id,last_error_code,promoted FROM listed WHERE ({}) AND (%s::bigint IS NULL OR job_id=%s)
""")

# A live worker can still have claimed a row between listing and promotion.
# Validate state and owner again, lock only the original rows and leave the
# lease token and every issuer-specific continuation untouched.
_DUE = sql.SQL("""
    SELECT jobs.job_id,jobs.job_type,subject.handle,subject.uid,sp.state AS coverage,sp.cursor,
           jobs.state='succeeded' AND (sp.cursor IS NULL OR (
               jobs.job_type='timeline' AND jobs.payload->>'backlog' IS DISTINCT FROM 'true'
               AND sp.state IN ('media_only','posts_only'))) AS fresh,
           (public_hold_until(jobs.payload) IS NOT NULL
            OR (jobs.last_error_code IS NOT DISTINCT FROM 'http_429' AND jobs.run_after>now())
            OR EXISTS (SELECT FROM provider_cooldowns WHERE retry_at>now()
                AND provider=CASE WHEN {mirror_enabled} AND jobs.job_type='status' AND sp.cursor IS NOT NULL
                       AND jobs.payload->>'mirrorCursor'='true' THEN 'fxembed_mirror' ELSE {issuer} END)
            OR EXISTS (SELECT FROM timeline_health h WHERE h.source={series} AND h.retry_at>now()
                AND jobs.job_type='timeline' AND h.route=jobs.payload->>'profileRoute'
                AND h.pagination=(sp.cursor IS NOT NULL))) AS waiting
    FROM jobs
    CROSS JOIN LATERAL (SELECT public_job_owner(jobs.payload) AS uid,
        coalesce(jobs.payload->>'handle',jobs.payload->>'replyHandle') AS handle) subject
    LEFT JOIN source_progress sp ON sp.scope=coalesce(jobs.payload->>'scope',jobs.job_id::text)||':fxembed'
    WHERE jobs.job_id=ANY(%s::bigint[]) AND jobs.state=ANY(%s::text[])
      AND jobs.payload->>'source'='fxembed' AND NOT starts_with(jobs.dedupe_key,'enrich:')
      AND (jobs.state IN ('paused','dead_letter','succeeded') OR NOT jobs.payload ? 'forceNext'
           OR (%s AND jobs.payload->>'forceNext'='batch'))
      AND NOT jobs.payload ?| ARRAY['mark','privateUid','loginRequired','requiresLogin','mergedInto']
      AND (subject.uid IS NULL OR NOT subject.uid=ANY(%s::text[]))
      AND (subject.handle IS NULL OR NOT lower(subject.handle)=ANY(%s::text[]))
      AND (jobs.payload->>'userId' IS NULL OR jobs.payload->>'userId'=subject.uid)
      AND (jobs.payload->>'checkpointOwner' IS NULL OR jobs.payload->>'checkpointOwner'=subject.uid)
      AND (jobs.payload->'pool'->>'uid' IS NULL OR jobs.payload->'pool'->>'uid'=subject.uid)
      AND NOT EXISTS (SELECT FROM private_fx_runs r WHERE r.job_id=jobs.job_id OR
           (r.state IN ('queued','running','waiting','retry') AND (r.target_uid=subject.uid
             OR r.subject=coalesce(subject.handle,jobs.payload->>'id'))))
      AND NOT EXISTS (SELECT FROM private_fx_progress WHERE job_id=jobs.job_id)
      AND NOT EXISTS (SELECT FROM exclusions WHERE post_id IN (jobs.payload->>'id',jobs.payload->>'anchorPostId'))
      AND NOT EXISTS (SELECT FROM remote_posts WHERE post_id=jobs.payload->>'anchorPostId' AND resolved_at IS NULL)
      AND NOT EXISTS (SELECT FROM private_fx_items WHERE post_id=jobs.payload->>'anchorPostId')
      AND (jobs.state IN ('ready','succeeded') OR jobs.last_error_code ~ '^http_5[0-9][0-9]$'
           OR jobs.last_error_code IN ('http_401','http_408','http_425','http_429','lease_expired',
             'route_cooling','source_unconfirmed','issuer_retry','profile_unconfirmed','source_unavailable',
             'invalid_response','missing_replies','ReadTimeoutError','TimeoutError','ConnectTimeoutError',
             'ConnectionResetError','ConnectionError','NewConnectionError','NameResolutionError','ProtocolError',
             'URLError','retry_exhausted','repeated_cursor','repeated_page','page_budget','invalid_cursor',
             'unparsed_records','SourceError','unknown','missing','unknown_error','missing_response',
             'pool_unavailable','pool_mixed','MaxRetryError','ProxyError','OSError','ServerDisconnectedError')
           OR (jobs.last_error_code='reply_scope_changed' AND jobs.payload->>'replyQueue'='true')
           OR jobs.last_error_code IN ('http_404','post_unavailable','status_unavailable')
           OR (jobs.last_error_code='timeline_owner_mismatch' AND jobs.job_type='status'
               AND jobs.payload->>'replyQueue'='true')
           OR (jobs.last_error_code='http_403' AND NOT jobs.payload ?| ARRAY['publicReview','sourceRefused'])
           OR jobs.last_error_code IS NULL)
      AND ({stage})
    ORDER BY jobs.job_id FOR UPDATE OF jobs SKIP LOCKED
""")

_PROMOTE = sql.SQL("""
    WITH due AS ({due}), chosen AS (
        SELECT DISTINCT ON (job_type,handle,uid) job_id,handle,uid,coverage,gen_random_uuid()::text AS scope
          FROM due WHERE fresh AND job_type='timeline'
         ORDER BY job_type,handle,uid,job_id DESC
    ), scans AS (
        INSERT INTO jobs(job_type,dedupe_key,payload)
        SELECT 'timeline',c.scope,jsonb_strip_nulls(jsonb_build_object(
             'scope',c.scope,'handle',t.handle,'source','fxembed','userId',t.user_id,
             'anchorUserId',t.user_id,'coverageCheck',c.coverage,'forceNext',%s::text,
             'recent',cardinality(t.head_ids)>0,'anchors',t.head_ids))
          FROM chosen c JOIN targets t ON t.handle=c.handle AND t.user_id=c.uid
         WHERE t.source='fxembed' AND t.state IN ('waiting','ready')
           AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline' AND n.payload->>'handle'=c.handle
               AND n.payload->>'backlog' IS DISTINCT FROM 'true' AND
                   (n.state IN ('ready','leased') OR (n.job_id>c.job_id AND n.state IN ('paused','dead_letter'))))
        RETURNING job_id,payload
    ), linked AS (
        UPDATE jobs j SET payload=j.payload||jsonb_build_object('coverageFollowup',s.job_id)
          FROM due d JOIN scans s ON s.payload->>'handle'=d.handle
         WHERE j.job_id=d.job_id AND d.fresh AND d.job_type='timeline'
    ), resumed AS (
        UPDATE jobs j SET state='ready',updated_at=clock_timestamp(),
            run_after=CASE WHEN j.last_error_code='http_429' THEN greatest(j.run_after,now())
                           ELSE least(j.run_after,now()) END,
            attempts=CASE WHEN j.state='ready' THEN j.attempts ELSE 0 END,
            last_error_code=CASE WHEN j.state='ready' THEN j.last_error_code END,
            payload=(CASE WHEN j.state='ready' THEN {retry_payload}
                     ELSE {retry_payload}-'publicReview'-'publicHandoff'-'verifyMissing' END)
                     ||jsonb_build_object('forceNext',%s::text)
          FROM due d WHERE d.job_id=j.job_id AND NOT (d.fresh AND d.job_type='timeline')
        RETURNING j.job_id,j.job_type,j.payload
    ), syncing AS (
        UPDATE targets t SET state='syncing' WHERE t.source='fxembed' AND t.state<>'disabled'
          AND t.handle IN (SELECT payload->>'handle' FROM scans UNION ALL
              SELECT payload->>'handle' FROM resumed WHERE job_type='timeline'
               AND payload->>'backlog' IS DISTINCT FROM 'true')
    )
    SELECT d.job_id,r.job_id AS actual_id,d.waiting FROM due d JOIN resumed r USING(job_id)
    UNION ALL SELECT d.job_id,s.job_id,d.waiting FROM chosen c JOIN due d USING(job_id) JOIN scans s ON s.payload->>'handle'=c.handle
""")


def force_run(db, data):
    category = data.get("filter")
    if not isinstance(category, str) or category not in _FILTERS or data.keys() - {"filter", "id"}:
        raise ValueError("请选择一个待处理分类。")
    single = "id" in data
    jid = str(data["id"]) if single else None
    if single and (not re.fullmatch("[1-9][0-9]{0,18}", jid) or int(jid) > 2**63 - 1):
        raise ValueError("任务编号无效。")
    guard(db)
    private = private_targets.list_targets(db)
    names = [i["target"].lower() for i in private if i["kind"] == "timeline"]
    owners = [i["uid"] for i in private if i["kind"] == "timeline" and i["uid"]]
    matched = db.execute(
        _MATCHES.format(sql.SQL(_FILTERS[category]), superseded=sql.SQL(pending.HIDDEN),
                        checks=sql.SQL(pending.COVERAGE_HISTORY),
                        coverage=sql.SQL(pending.needs_coverage("p"))),
        (pool_client.enabled(), [int(i["id"]) for i in private], names, jid, jid),
    ).fetchall()
    states = {"paused": ["paused", "dead_letter"], "partial": ["succeeded"]}.get(category, ["ready"])
    priority = "single" if single else "batch"
    promoted = []
    if matched:
        args = (
            [r["job_id"] for r in matched],
            states,
            single,
            owners,
            names,
            priority,
            priority,
        )
        if category == "partial":
            # Group completed history and heads in the same pass so that an
            # account gets only one new coverage scan.
            # Several completed backlog rows can share an exhausted tab.
            # Link all of them to one new scan without reopening old leases.
            stages = [
                sql.SQL("""({}) OR ({}) OR (
                    jobs.job_type='timeline' AND jobs.payload->>'backlog'='true'
                    AND sp.cursor IS NULL AND {}
                    AND NOT EXISTS (SELECT FROM jobs n WHERE n.job_type='timeline'
                        AND n.payload->>'handle'=subject.handle
                        AND n.state IN ('ready','leased','paused','dead_letter')
                        AND coalesce(n.payload->>'profileRoute','replies')=
                            coalesce(jobs.payload->>'profileRoute','replies'))
                )""").format(
                    bulk_retry._FOREGROUND,
                    bulk_retry._FOLLOWUPS,
                    handoff.PUBLIC_SUBJECT,
                )
            ]
        else:
            stages = [bulk_retry._FOREGROUND, bulk_retry._FOLLOWUPS]
        mirror_enabled = sql.Literal(bool(secondary_origin()))
        for stage in stages:
            promoted.extend(
                db.execute(
                    _PROMOTE.format(
                        due=_DUE.format(stage=stage, mirror_enabled=mirror_enabled,
                                        issuer=source_admission.issuer_key(), series=source_admission.issuer_key(series=True)),
                        retry_payload=retry_scope.retry_payload(sql.SQL("j.payload")),
                    ),
                    args,
                ).fetchall()
            )
    if single and not promoted:
        if not matched:
            return {"error": "任务已离开此分类、已被排除或需要单独授权，请刷新后核对。"}
        if matched[0]["promoted"]:
            return {"error": "任务已优先排队，来源限流解除后会自动继续。"}
        reason = {
            "manual_pause": "这项任务已手动暂停，请单独恢复。",
            "http_403": "来源拒绝了访问，或当前没有可用的公开读取权限。",
            "sources_forbidden": "多个公开来源均拒绝访问，请单独核实权限。",
            "profile_suspended": "来源报告账号已停用，请先核实账号状态。",
            "reply_scope_changed": "原帖或账号当前无法公开读取，已保存的快照仍可查看。",
            "http_404": "原链接暂时不可用，请检查目标后单独更新快照。",
            "http_410": "来源已移除此内容，本站保留原有快照。",
        }.get(matched[0]["last_error_code"])
        return {"error": reason or "目标或权限已变化，或已有相同任务排队。请刷新后核对。"}
    # A promotion can create a fresh ID or change the required operation.
    # With a custom catalogue, even an unpinned head may have only one
    # capable reader. Re-evaluate the actual promoted IDs in one query.
    custom = bool(source_admission.customized())
    waiting = {row["actual_id"] for row in promoted if custom or row["waiting"]}
    if waiting and (custom or pool_client.enabled() or secondary_origin()):
        readers = db.execute(
            sql.SQL("SELECT job_id FROM ({}) available WHERE job_id=ANY(%s::bigint[])").format(
                public_sources.ready_alternatives(include_direct=custom)
            ),
            (list(waiting),),
        )
        waiting.difference_update(row["job_id"] for row in readers)
    result = {
        "queued": len(promoted),
        "waiting": len(waiting),
        "skipped": len(matched) - len(promoted),
    }
    if category == "paused" and result["skipped"]:
        done = {r["job_id"] for r in promoted}
        denied = {
            "sources_forbidden",
            "post_deleted",
            "post_restricted",
            "post_protected",
            "profile_suspended",
            "post_login_required",
            "profile_login_required",
            "profile_protected",
            "http_403",
            "http_410",
        }
        restricted = sum(r["last_error_code"] in denied for r in matched if r["job_id"] not in done)
        review = sum(r["last_error_code"] == "profile_suspected" for r in matched if r["job_id"] not in done)
        result["blocked"] = {
            "restricted": restricted,
            "review": review,
            "other": result["skipped"] - restricted - review,
        }
    return result

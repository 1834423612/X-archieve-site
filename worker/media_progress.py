"""Read-only media progress. Only public, finite categories ever reach readers."""

# Never send the raw error, URL, lease owner, or provider message to the UI.
# A new lease may still have its previous error until the verified commit.
_STATE = """CASE
    WHEN mv.state='unavailable' THEN 'unavailable'
    WHEN j.state IN ('paused','dead_letter') AND j.last_error_code IN ('edge_too_large','MediaLimitError') THEN 'too_large'
    WHEN j.state='paused' THEN 'paused'
    WHEN j.state='leased' AND j.lease_until>now() THEN 'downloading'
    WHEN j.state IN ('ready','leased') THEN
        CASE WHEN j.attempts>0 OR mv.state='failed' OR j.last_error_code IS NOT NULL
             THEN 'retrying' ELSE 'queued' END
    WHEN mv.state IN ('verified','stored') THEN 'missing'
    ELSE 'failed' END"""

_ISSUE = """CASE
    WHEN j.state='leased' AND j.lease_until>now() THEN NULL
    WHEN j.last_error_code IS NULL THEN NULL
    WHEN j.last_error_code ~ '^(edge_upstream_|http_)[1-5][0-9]{2}$'
        THEN 'upstream_' || right(j.last_error_code, 3)
    WHEN j.last_error_code='edge_too_large' THEN 'too_large'
    WHEN j.last_error_code='MediaLimitError' THEN 'local_limit'
    WHEN j.last_error_code='edge_resource_limit' THEN 'worker_limit'
    WHEN j.last_error_code='edge_daily_limit' THEN 'worker_daily'
    WHEN j.last_error_code='edge_busy' THEN 'worker_busy'
    WHEN j.last_error_code IN ('edge_config','edge_auth','edge_bad_limit','edge_not_configured',
        'edge_invalid_limit','edge_unauthorized','edge_wrong_bucket') THEN 'worker_config'
    WHEN j.last_error_code IN ('edge_unreachable','edge_channel','edge_protocol','edge_unavailable',
         'edge_invalid_body','edge_invalid_json','edge_json_required','edge_no_query','edge_not_found')
        OR j.last_error_code ~ '^edge_http_[0-9]{3}$' THEN 'worker_connection'
    WHEN j.last_error_code IN ('edge_path_conflict','edge_stage_mismatch','edge_hash_mismatch',
        'edge_receipt_mismatch','edge_object_mismatch','edge_invalid_object','edge_invalid_stage',
         'MediaChecksumError') THEN 'integrity'
    WHEN j.last_error_code IN ('edge_storage_unavailable','edge_stage_missing','ClientError',
        'NoCredentialsError','EndpointConnectionError','PermissionError') THEN 'storage'
    WHEN j.last_error_code IN ('edge_incomplete','edge_invalid_size') THEN 'incomplete'
    WHEN j.last_error_code IN ('edge_invalid_source','edge_mp4_required','edge_invalid_format',
        'edge_invalid_image','edge_invalid_video','edge_bad_mime','edge_bad_encoding','edge_invalid_metadata',
        'edge_invalid_media','MediaFormatError','UnidentifiedImageError') OR starts_with(j.last_error_code,'video_') THEN 'format'
    WHEN j.last_error_code IN ('ReadTimeoutError','ConnectTimeoutError','TimeoutError',
        'ConnectionError','ProtocolError','SSLError') THEN 'network'
    WHEN j.last_error_code='manual_pause' THEN 'manual'
    ELSE 'unknown' END"""

_JOB = "j.job_type='download' AND j.dedupe_key=mv.variant_id::text AND j.media_variant_id=mv.variant_id"

# The verified path still avoids the jobs table entirely. All pending details
# are fetched in the same lookup, including the feed, history and poll images.
MEDIA_STATUS = f"""jsonb_build_object('id',mv.variant_id::text,
    'width',mv.width,'height',mv.height,'duration',mv.duration_seconds) ||
    CASE WHEN mv.state='verified' AND EXISTS(
        SELECT FROM object_replicas r WHERE r.object_sha256=mv.object_sha256
            AND r.state='verified' AND NOT r.retired)
    THEN jsonb_build_object('status','ready','url','/api/media/'||mv.variant_id)
    ELSE jsonb_build_object('url',NULL) || coalesce((
        SELECT jsonb_strip_nulls(jsonb_build_object('status',{_STATE},'issue',{_ISSUE}))
        FROM jobs j WHERE {_JOB}
    ),jsonb_build_object('status', CASE WHEN mv.state='unavailable' THEN 'unavailable'
        WHEN mv.state IN ('verified','stored') THEN 'missing' ELSE 'failed' END))
    END"""

# Only incomplete mandatory variants consult the scheduler. Never sum jobs or
# replica rows: either can outnumber files, and one slot may need several variants.
_INCOMPLETE = f"""
missing_variants AS MATERIALIZED (
    SELECT mv.slot_id,mv.variant_id,mv.state FROM media_variants mv
    LEFT JOIN object_replicas r ON mv.state='verified' AND r.object_sha256=mv.object_sha256
        AND r.state='verified' AND NOT r.retired
    WHERE mv.required_for_slot AND r.object_sha256 IS NULL
), pending_media AS MATERIALIZED (
    SELECT DISTINCT ON (slot_id) * FROM (
        SELECT mv.slot_id,mv.variant_id,{_STATE} AS status,{_ISSUE} AS issue,
            CASE WHEN j.state IN ('paused','dead_letter') AND mv.state NOT IN ('verified','unavailable')
                 THEN j.job_id::text END AS retry_id, j.attempts
        FROM missing_variants mv
        LEFT JOIN LATERAL (SELECT job_id,attempts,state,lease_until,last_error_code FROM jobs j
                           WHERE {_JOB} LIMIT 1) j ON true
    ) attempts
    ORDER BY slot_id, CASE status WHEN 'queued' THEN 3 WHEN 'downloading' THEN 2
                                 WHEN 'retrying' THEN 1 ELSE 0 END, variant_id
)
"""

_PAGE = 8


def _issues(visible):
    return f""", problems AS MATERIALIZED (
        SELECT * FROM pending_media WHERE status NOT IN ('queued','downloading')
        AND slot_id < %s ORDER BY slot_id DESC LIMIT {_PAGE + 1}
    ), details AS (
        SELECT pr.slot_id, pr.variant_id::text id,pr.status,pr.retry_id AS "retryId",pr.attempts,
               coalesce(pr.issue,CASE WHEN pr.status IN ('unavailable','missing') THEN pr.status
                                      ELSE 'unknown' END) AS reason,
               s.role,s.media_kind kind,s.slot_index AS "slotIndex",
               CASE WHEN {visible} THEN p.post_id END AS "postId", u.user_id AS "userId"
        FROM (SELECT * FROM problems ORDER BY slot_id DESC LIMIT {_PAGE}) pr
        JOIN media_slots s USING(slot_id)
        LEFT JOIN post_versions pv ON pv.version_id=s.post_version_id
        LEFT JOIN posts p ON p.post_id=pv.post_id
        LEFT JOIN user_snapshots u ON u.snapshot_id=s.user_snapshot_id
    ), media_page AS (
        SELECT coalesce(jsonb_agg(to_jsonb(d)-'slot_id' ORDER BY slot_id DESC),'[]') AS issues,
            CASE WHEN (SELECT count(*) FROM problems)>{_PAGE} THEN min(slot_id)::text END AS next
        FROM details d
    )"""


def page(db, visible, before):
    return db.execute(
        "WITH " + _INCOMPLETE + _issues(visible) + " SELECT * FROM media_page",
        (before,),
    ).fetchone()


def totals(db, subjects, visible):
    return db.execute(
        subjects + ", " + _INCOMPLETE + _issues(visible) + """
        SELECT (SELECT count(*) FROM posts WHERE NOT is_stub) posts,
            (SELECT count(*) FROM subjects) accounts,
            (SELECT count(*) FROM media_slots) AS "discoveredMedia",
            (SELECT count(DISTINCT slot_id) FROM media_variants WHERE required_for_slot)
                - count(*) AS "verifiedMedia",
            (SELECT to_jsonb(m) FROM media_page m) || jsonb_build_object(
                'queued', count(*) FILTER (WHERE status='queued'),
                'downloading', count(*) FILTER (WHERE status='downloading'),
                'retrying', count(*) FILTER (WHERE status='retrying'),
                'failed', count(*) FILTER (WHERE status NOT IN ('queued','downloading','retrying'))
            ) AS "mediaProgress"
        FROM pending_media""",
        (2**63 - 1,),
    ).fetchone()

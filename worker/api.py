"""Private archive HTTP API. Reads never contact a source provider."""

import contextlib
import hmac
import os
import re
from datetime import UTC, date, datetime, time, timezone
from decimal import Decimal
from urllib.parse import urlsplit

import urllib3
from flask import Flask, Response, abort, g, jsonify, request
from psycopg import DataError, IntegrityError, OperationalError
from psycopg.pq import TransactionStatus
from psycopg.types.json import Jsonb
from waitress import serve
from werkzeug.exceptions import HTTPException

from . import (
    author_annotations,
    bulk_retry,
    capture_plan,
    crawl,
    force_run,
    media_progress,
    membership,
    private_fx,
    private_manual,
    private_runs,
    provider_limit,
    public_once,
    queue_wakeup,
    reader,
    route_health,
    scoped_reads,
    site_auth,
    sources,
)
from .backup import recover_exclusions
from .database import ROOT, connect, migrate
from .deletions import remove_posts
from .export_jobs import exports, prepare_export_retry
from .imports import import_collection_text
from .ingest import guard, handle, identifier, queue
from .media import UpstreamError, open_object, readable
from .organize import organize
from .personal_imports import imports as personal_imports
from .signed_media import signed_url
from .site_password import change_password
from .site_roles import change_role
from .streaming import serve_bytes
from .xkit_import import import_document

app = Flask(__name__)

# All one-off reads are explicit. Never accept a URL, cursor, provider or grant
# from the client. A private request always goes through the private blueprint.


def _manual_choice(data, *, private=False):
    keys = {"section", "confirm", "authorId"}
    if private:
        keys.update(("handle", "reviewedAt"))
    if (data.keys() - keys or data.get("confirm") is not True or data.get("section") not in capture_plan.SECTIONS
            or ("reviewedAt" in data and not isinstance(data["reviewedAt"], str))):
        raise ValueError("请选择一项内容并确认本次抓取。")
    return data["section"], identifier(data["authorId"]) if "authorId" in data else None


@private_fx.private_fx.post("/once")
def private_capture_once():
    data = private_fx._body()
    section, uid = _manual_choice(data, private=True)
    return private_manual.execute(
        handle(data.get("handle")).lower(), section, confirm=True,
        reviewed_at=data.get("reviewedAt"), expected_uid=uid,
    )


site_auth.auth.post("/password")(change_password)
site_auth.auth.patch("/users/<int:user_id>/role")(change_role)
app.register_blueprint(site_auth.auth)
app.register_blueprint(personal_imports)
app.register_blueprint(organize)
app.register_blueprint(exports)
app.register_blueprint(private_fx.private_fx)
app.register_blueprint(private_runs.admin)
app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024


def tailnet_origin(value):
    if not os.getenv("ARCHIVE_API_SOCKET"):
        return False
    port = "3000"
    with contextlib.suppress(OSError, UnicodeError):
        port = (ROOT / ".runtime/web.port").read_text(encoding="ascii").strip()
    return any(
        value.removesuffix("/") == f"http://{host.strip().lower()}:{port}"
        for host in os.getenv("ARCHIVE_TAILSCALE_HOSTS", "").split(",")
        if host.strip()
    )


def safe_origin(value):
    try:
        u = urlsplit(value)
        if u.scheme not in ("http", "https") or u.username or u.password:
            return False
        if u.hostname in ("127.0.0.1", "localhost", "::1") or tailnet_origin(value):
            return True
        return bool(
            (os.getenv("ARCHIVE_PASSWORD") or
             (os.getenv("ARCHIVE_PRODUCTION") == "1" and u.scheme == "https"))
            and value.rstrip("/") == os.getenv("ARCHIVE_PUBLIC_ORIGIN")
        )
    except ValueError:
        return False


@app.before_request
def private():
    origin = request.headers.get("Origin")
    forwarded = request.headers.get("X-Forwarded-Host")
    fx_action = request.blueprint in ("private_fx", "fx_admin")
    if fx_action and not (
        urlsplit(request.host_url).hostname in ("127.0.0.1", "localhost", "::1")
        or tailnet_origin(request.host_url)
        or (
            os.getenv("ARCHIVE_PRODUCTION") == "1"
            and request.is_secure
            and request.host_url.removesuffix("/") == os.getenv("ARCHIVE_PUBLIC_ORIGIN")
        )
    ):
        abort(403)
    if (
        not safe_origin(request.host_url)
        or (origin and not safe_origin(origin))
        or (
            origin
            and (tailnet_origin(request.host_url) or tailnet_origin(origin))
            and origin != request.host_url.removesuffix("/")
        )
        or (
            forwarded
            and not safe_origin(
                (request.headers.get("X-Forwarded-Proto", "http").split(",")[0]) + "://" + forwarded
            )
        )
    ):
        abort(403)
    secret = os.getenv("ARCHIVE_PASSWORD")
    if secret:
        auth = request.authorization
        if (
            not auth
            or auth.type != "basic"
            or not hmac.compare_digest((auth.password or "").encode(), secret.encode())
        ):
            return Response(
                status=401,
                headers={"WWW-Authenticate": 'Basic realm="Private archive", charset="UTF-8"'},
            )
    g.site_user = None
    g.member = None
    if fx_action or os.getenv("ARCHIVE_REQUIRE_LOGIN", "1") != "0":
        if origin and origin != request.host_url.removesuffix("/"):
            abort(403)
        if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get(
            "Sec-Fetch-Site", "same-origin"
        ) != "same-origin":
            abort(403)
        if request.endpoint in {
            "feed", "all_accounts", "account", "author_alias", "author_history",
            "detail", "marks", "status", "polls", "media_status", "media",
        }:
            request.environ["xarchive.reader_stack"] = contextlib.ExitStack()
        if mismatch := site_auth.check_viewer():
            return mismatch
        if request.blueprint != "site_auth" and request.endpoint != "health":
            g.site_user = site_auth.current_user()
            if not g.site_user:
                return jsonify(error="请先登录备份站。"), 401
            if fx_action and not request.headers.get("X-Archive-User"):
                return jsonify(error="请从当前管理员的归档页面操作。"), 400
            if g.site_user["role"] != "admin":
                g.member = g.site_user
                if request.blueprint != "personal_imports":
                    membership.check_access(g.member)
    if request.blueprint == "personal_imports" and request.mimetype == "application/octet-stream":
        return None
    if request.method in ("POST", "PUT", "PATCH") and not request.is_json:
        abort(415)


@contextlib.contextmanager
def reader_connection(*, owner=None, profile=False):
    # Commit (or roll back) at the handler boundary, before any streaming.
    with request.environ.pop("xarchive.reader_stack", contextlib.ExitStack()) as stack:
        db = request.environ.pop("xarchive.reader_db", None)
        if db is None:
            db = stack.enter_context(connect())
        if g.member:
            membership.scope(db, g.member)
            if request.endpoint in {"feed", "account", "all_accounts", "detail"}:
                db = scoped_reads.Reader(
                    db, owner=owner, profile=profile,
                    parents=request.args.get("kind") == "reply" and request.args.get("includeParents") == "1",
                )
        yield db


@app.teardown_request
def close_unused_reader(error):
    # An invalid viewer, permission or input can stop dispatch after auth.
    if stack := request.environ.pop("xarchive.reader_stack", None):
        stack.close()


@app.after_request
def private_cache(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@app.errorhandler(ValueError)
@app.errorhandler(DataError)
@app.errorhandler(IntegrityError)
def invalid(exc):
    return jsonify(error=str(exc)[:180] if isinstance(exc, ValueError) else "Invalid archive data"), 400


@app.errorhandler(OperationalError)
def database_unavailable(exc):
    return jsonify(error="暂时无法连接归档数据库，请稍后重试。"), 503, {"Retry-After": "5"}


@app.errorhandler(HTTPException)
def http_error(exc):
    return jsonify(error=exc.name), exc.code


def body():
    data = request.get_json()
    if not isinstance(data, dict):
        raise ValueError("Expected a JSON object")
    return data


@app.get("/api/health")
def health():
    # A probe of Waitress must not compete with the queue for a DB slot.
    if request.method != "HEAD":
        with connect() as db:
            db.execute("SELECT 1")
    return jsonify(status="ok")


@app.get("/api/feed")
def feed():
    with reader_connection(owner=request.args.get("owner")) as db:
        return reader.feed(
            db, request.args, viewer=g.site_user["id"] if g.site_user else None,
            linked_only=bool(g.member),
        )


@app.get("/api/accounts")
def all_accounts():
    limit = request.args.get("limit")
    if limit is not None:
        if not re.fullmatch(r"[1-9][0-9]?", limit) or int(limit) > 20:
            raise ValueError("作者数量应为 1 至 20。")
        limit = int(limit)
    with reader_connection() as db:
        if g.member:
            return {"accounts": membership.accounts(db, limit)}
        return {"accounts": reader.accounts(db, limit=limit)}


@app.get("/api/accounts/<uid>")
def account(uid):
    with reader_connection(owner=uid, profile=True) as db:
        result = reader.accounts(db, uid)
        return {"account": result} if result else abort(404)


@app.put("/api/accounts/<uid>/alias")
def author_alias(uid):
    if not g.site_user:
        abort(401)
    with reader_connection() as db:
        return author_annotations.save(db, g.site_user["id"], identifier(uid), body())


@app.get("/api/accounts/<uid>/history")
def author_history(uid):
    if not g.site_user:
        abort(401)
    with reader_connection() as db:
        return author_annotations.history(db, identifier(uid), request.args.get("before"))


@app.get("/api/posts/<pid>")
def detail(pid):
    with reader_connection() as db:
        return reader.detail(
            db, identifier(pid), event_id=request.args.get("eventId"), reply_cursor=request.args.get("replyCursor")
        ) or abort(404)


@app.put("/api/posts/<pid>/marks")
def marks(pid):
    data = body()
    if not data or any(
        k not in ("liked", "bookmarked") or type(v) is not bool for k, v in data.items()
    ):
        raise ValueError("Invalid collection selection")
    with reader_connection() as db:
        if g.member:
            return membership.mark(db, pid, data)
        # A row update serializes competing edits and deletion of this post.
        # Unrelated ingestion, downloads and exports must not stall this click.
        row = db.execute(
            """UPDATE marks SET liked=coalesce(%s,liked),bookmarked=coalesce(%s,bookmarked)
                         WHERE post_id=%s RETURNING liked,bookmarked""",
            (data.get("liked"), data.get("bookmarked"), identifier(pid)),
        ).fetchone()
        return row or abort(404)


@app.delete("/api/posts/<pid>")
def remove(pid):
    with reader_connection() as db:
        if g.member:
            return membership.remove_post(db, pid)
        result = remove_posts(db, [pid], request.headers.get("Idempotency-Key"))
        return {**result, "excluded": pid}


@app.delete("/api/media/<int:vid>")
def remove_media(vid):
    if not g.member:
        abort(403)
    with reader_connection() as db:
        return membership.remove_media(db, vid)


@app.get("/api/mine")
def my_archive():
    if not g.site_user:
        abort(401)
    with connect() as db:
        return membership.mine(db, g.site_user)


@app.route("/api/personal/bindings", methods=["GET", "POST"])
def bindings():
    if not g.site_user:
        abort(401)
    with connect() as db:
        result, summary = membership.bindings(db, g.site_user, body() if request.method == "POST" else None)
    _notify_capture(summary)
    return result


@app.post("/api/import")
def import_page():
    with connect() as db:
        return import_document(db, body())


@app.post("/api/import-collection")
def collection_file():
    data = body()
    if not isinstance(data.get("text"), str) or type(data.get("enrich", False)) is not bool:
        raise ValueError("Expected an export file as text")
    with connect() as db:
        return import_collection_text(db, data["text"], data.get("enrich", False))


@app.post("/api/targets")
def target():
    data = body()
    name = handle(str(data.get("handle", "")).strip().removeprefix("@")).lower()
    with connect() as db:
        items = [("handle", name)]
        result = submit(db, items, capture_plan.policies(items, data.get("strategies")))
    _notify_capture(result)
    return {"handle": name, "duplicate": bool(result["duplicates"]), **result}, 201


@app.post("/api/capture")
def capture():
    data = body()
    kind, pid = crawl.parse_item(data.get("url"))
    if kind != "status":
        raise ValueError("请提供 X 帖子链接。")
    with connect() as db:
        items = [(kind, pid)]
        result = submit(db, items, capture_plan.policies(items, data.get("strategies")))
        if result["excluded"]:
            abort(409)
    _notify_capture(result)
    return {
        "queued": pid if result["queued"] else None,
        "duplicate": bool(result["duplicates"]),
        "duplicates": result["duplicates"],
        "linked": result.get("linked", 0),
    }, 202


@app.get("/api/crawl")
def crawl_status():
    with connect() as db:
        # Leasing continues while the dashboard is being assembled. Keep all
        # counts, rows and source assignments on the same read-only snapshot.
        if db.info.transaction_status == TransactionStatus.IDLE:
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        session = private_fx.dashboard(db, defer_totals=request.args.get("privateTotals") == "defer")
        return {
            **crawl.dashboard(db, request.args, private=session.get("targets", [])),
            "privateFx": session,
        }


@app.post("/api/crawl/preview")
def crawl_preview():
    data = body()
    kind, target = crawl.parse_item(data.get("text"))
    related = data.get("related", [])
    if not isinstance(related, list) or len(related) > 49 or any(
        not isinstance(item, str) or not re.fullmatch(r"[1-9][0-9]{0,31}", item) for item in related
    ):
        raise ValueError("关联的帖子编号无效。")
    if g.member and (not g.member["canCaptureAccount" if kind == "handle" else "canCapturePost"]
                     or (related and not g.member["canCapturePost"])):
        abort(403)
    known = {}
    with reader_connection() as db:
        if related:
            known = capture_plan.related_authors(db, related + ([target] if kind == "status" else []))
        author = known.get(target) if related and kind == "status" else capture_plan.existing(db, kind, target)
        if not author and known:
            # An arbitrary path prefix is never authoritative. It may avoid a
            # redundant preview but cannot change a saved author or a job.
            hint = target if kind == "handle" else crawl.status_hint(data["text"])
            if hint and any((a["handle"] or "").lower() == hint for a in known.values()):
                return {"known": known, "author": None}
        readers = () if author else capture_plan.preview_readers(db, kind, target)
    result = {"author": author or capture_plan.preview(kind, target, readers)}
    if known:
        result["known"] = known
    return result


def _notify_capture(summary):
    # Call only after the connection context commits, never on a duplicate,
    # rejected request, or a link to an existing archive.
    if summary and (summary["added"] or summary["queued"]):
        queue_wakeup.notify(batch_size=summary["added"] + summary["queued"])


def submit(db, items, policies=None):
    if g.site_user:
        return membership.submit(db, g.site_user, items, policies=policies)
    return crawl.enqueue(db, items, policies=policies)


@app.post("/api/crawl")
def crawl_batch():
    data = body()
    items = crawl.parse_batch(data.get("text"))
    policies = capture_plan.policies(items, data.get("strategies"))
    with connect() as db:
        if g.member and set(data) - {"text", "strategies"}:
            abort(403)
        if "anchorPostId" in data:
            if "refresh" in data:
                raise ValueError("核对作者和更新帖子快照不能合并提交。")
            result = crawl.enqueue_anchor(db, items, data["anchorPostId"], policies=policies)
        elif "refresh" in data:
            result = crawl.enqueue(db, items, refresh=data["refresh"])
        else:
            result = submit(db, items, policies)
    _notify_capture(result)
    return result, 202


def _public_grant(db):
    if g.site_user and (denied := site_auth.lock_admin(db, g.site_user)):
        abort(denied[1])


@app.route("/api/targets/<name>/once", methods=["GET", "POST"])
def capture_once(name):
    name = handle(name).lower()
    if request.method == "POST":
        section, uid = _manual_choice(body())
    try:
        with connect() as db:
            task = private_manual.subject(db, name)
    except private_fx.Refused as exc:
        return private_fx.refused(exc)
    if request.method != "POST":
        if not task:
            return {"mode": "public"}
        result = {"mode": "private", "needsProfile": not task["resolvedUid"]}
        if task["reason"] == "sources_forbidden":
            result["reviewedAt"] = task["observedAt"]
        return result
    if task:
        return {"error": "此账号需使用个人会话，请重新打开单次抓取并确认。"}, 409
    try:
        return public_once.execute(name, section, expected_uid=uid, authorize=_public_grant)
    except (provider_limit.Waiting, route_health.Cooling):
        return {"error": "公开来源正在冷却，请稍后再试。"}, 429
    except UpstreamError as exc:
        if exc.status == 429 or exc.retry_after:
            return {"error": "来源暂时限流，请稍后再试。"}, 429
        return {"error": "来源暂时无法提供所选内容，已有归档已保留。"}, 502
    except sources.SourceError as exc:
        message = {
            "manual_busy": "此账号正在抓取，请等待本次抓取结束。",
            "profile_mismatch": "账号身份已变化，请刷新资料后重新确认。",
            "profile_suspected": "账号疑似停用，尚未核实，已保留原有归档。",
            "profile_suspended": "公开来源报告此账号已停用，已保留原有归档。",
            "profile_protected": "公开来源无权访问此账号，请从抓取管理核对个人会话授权。",
            "profile_login_required": "需要个人会话授权，请先在抓取管理中核对账号。",
            "timeline_owner_mismatch": "列表作者与所选账号不符，未保存。",
            "article_preview": "来源只返回了文章预览，未提供正文。本次未保存。",
        }.get(exc.code)
        if message:
            return {"error": message}, 409
        return {"error": "未能核对来源数据，已有归档已保留。"}, 502
    except (OSError, urllib3.exceptions.HTTPError):
        return {"error": "公开来源暂时无法连接，请稍后再试。"}, 502


@app.post("/api/targets/<name>/<action>")
def target_control(name, action):
    name = handle(name).lower()
    with connect() as db:
        if action == "policy":
            data = body()
            if set(data) != {"strategy"} or not isinstance(data["strategy"], dict):
                raise ValueError("请提交抓取选项。")
            item = ("handle", name)
            # Same lock order as the page scheduler: session, then ingest.
            private_runs._lock(db)
            guard(db)
            target = db.execute(
                "SELECT capture_policy FROM targets WHERE handle=%s FOR UPDATE", (name,)
            ).fetchone()
            if not target:
                abort(404)
            before = target["capture_policy"]
            strategy = data["strategy"]
            if "article" not in strategy and "article" in before:
                strategy = {**strategy, "article": before["article"]}
            policy = capture_plan.policies([item], [strategy])[item]
            # Older clients submit content switches only. Explicit true
            # re-enables the normal timer, stored as the default (absent).
            if "scheduled" not in data["strategy"] and before.get("scheduled") is False:
                policy["scheduled"] = False
            if policy != before:
                db.execute("UPDATE targets SET capture_policy=%s WHERE handle=%s", (Jsonb(policy), name))
            changed = capture_plan.content_changed(before, policy)
            wake = changed and private_runs.restart_for_policy(db, name)
            if changed:
                capture_plan.retire_disabled(db, name, policy)
                # A leased public page already re-reads the filter on save.
                # Reclaim only due work, preserving its scope and rate limits.
                db.execute(
                    """UPDATE jobs SET payload=payload||'{"forceNext":"single"}'::jsonb
                        WHERE job_type='timeline' AND state='ready'
                        AND payload->>'handle'=%s AND payload->>'source'='fxembed'
                        AND parent_job_id IS NULL AND NOT payload ? 'mark'""",
                    (name,),
                )
        elif not crawl.control_target(db, name, action):
            return jsonify(error="账号状态已变化，请刷新后再操作。"), 409
    if action == "policy":
        if wake:
            private_runs.WAKE.set()
        return {"handle": name, "capturePolicy": policy}
    return {"handle": name}


@app.post("/api/jobs/<int:jid>/pause")
def pause(jid):
    with connect() as db:
        if not crawl.pause_job(db, jid):
            return jsonify(error="只能暂停排队中或正在抓取的任务。"), 409
        return {"paused": str(jid)}


def _r2_cost(stored_bytes, reclaimable_bytes, reclaimable_files, as_of):
    # Constant footprint for one month, before account-wide free allowances
    # or requests. This archive's Standard subscription predates 2027.
    # https://developers.cloudflare.com/r2/pricing/
    rate = Decimal("0.015") if as_of < date(2027, 3, 15) else Decimal("0.0185")
    gb = (stored_bytes + 999_999_999) // 1_000_000_000
    return {
        "storedBytes": stored_bytes,
        "reclaimableBytes": reclaimable_bytes,
        "reclaimableFiles": reclaimable_files,
        "billableGB": gb,
        "rateUSD": float(rate),
        "monthlyUSD": float(rate * gb),
        "currency": "USD",
        "storageClass": "Standard",
    }


@app.get("/api/storage")
def storage_summary():
    # Media counts readable digests once. R2 bills every physical copy until
    # deletion, including retired generations and unreferenced uploads.
    with connect() as db:
        row = db.execute("""
            WITH links AS (
                SELECT object_sha256, count(*) AS refs FROM media_variants
                WHERE state='verified' GROUP BY object_sha256
            ), copies AS (
                SELECT object_sha256,count(*) FILTER(WHERE NOT retired) AS n,
                       count(*) FILTER(WHERE backend='r2' AND NOT retired) AS cloud,
                       count(*) FILTER(WHERE backend='r2' AND retired) AS old_cloud,
                       count(*) FILTER(WHERE backend='local' AND NOT retired) AS disk
                FROM object_replicas WHERE state='verified'
                GROUP BY object_sha256
            ), inventory AS (
                SELECT size_bytes,content_type,refs,n,cloud,old_cloud,disk,
                       CASE WHEN cloud+old_cloud=0 THEN 0
                            WHEN refs IS NULL AND NOT EXISTS (
                                SELECT 1 FROM object_references r WHERE r.sha256=c.object_sha256
                            ) THEN cloud+old_cloud
                            WHEN n>0 THEN old_cloud
                            ELSE 0 END AS reclaimable
                FROM copies c JOIN objects o ON o.sha256=c.object_sha256
                LEFT JOIN links USING(object_sha256)
            ), footprint AS (
                SELECT coalesce(sum(size_bytes*(cloud+old_cloud)),0)::bigint stored_bytes,
                       coalesce(sum(size_bytes*reclaimable),0)::bigint reclaimable_bytes,
                       coalesce(sum(reclaimable),0)::bigint reclaimable_files
                FROM inventory
            ), media AS (
                SELECT count(*) files,coalesce(sum(size_bytes),0)::bigint bytes,
                       coalesce(sum(refs),0)::bigint AS "references",
                       count(*) FILTER(WHERE refs>1) AS "sharedFiles",
                       coalesce(sum(size_bytes*(refs-1)),0)::bigint AS "savedBytes",
                       count(*) FILTER(WHERE content_type LIKE 'image/%') images,
                       count(*) FILTER(WHERE content_type LIKE 'video/%') videos,
                       coalesce(sum(n),0)::bigint replicas,
                       coalesce(sum(size_bytes*n),0)::bigint AS "replicaBytes",
                       coalesce(sum(size_bytes*cloud),0)::bigint AS "r2Bytes",
                       coalesce(sum(size_bytes*disk),0)::bigint AS "localBytes"
                FROM inventory WHERE refs IS NOT NULL AND n>0
            )
            SELECT * FROM footprint CROSS JOIN media""").fetchone()
        row["r2Cost"] = _r2_cost(
            row.pop("stored_bytes"),
            row.pop("reclaimable_bytes"),
            row.pop("reclaimable_files"),
            datetime.now(UTC).date(),
        )
        return row


@app.get("/api/status")
def status():
    with reader_connection() as db:
        if g.member:
            return membership.status(db)
        summary = request.args.get("summary")
        if summary == "target":
            return {"targets": crawl.targets(db, owner=identifier(request.args.get("owner")))}
        totals = media_progress.totals(db, reader.ARCHIVE_SUBJECTS, reader.VISIBLE_LINK)
        sidebar = summary == "sidebar"
        targets = crawl.targets(db, preview=sidebar)
        if summary in ("1", "sidebar"):
            if sidebar:
                # Keep the true total and newest sync across all targets,
                # even though the sidebar displays just the first three.
                summary_row = db.execute(
                    """SELECT count(*) AS "targetCount",max(last_success) AS latest,
                       (SELECT count(*) FROM jobs WHERE state IN ('ready','leased')) AS pending FROM targets"""
                ).fetchone()
                if summary_row["latest"]:
                    summary_row["latest"] = summary_row["latest"].isoformat()
            else:
                summary_row = db.execute(
                    "SELECT count(*) AS pending FROM jobs WHERE state IN ('ready','leased')"
                ).fetchone()
            return {**totals, "targets": targets, **summary_row}
        jobs = db.execute(
            """SELECT job_id::text id,job_type type,state,last_error_code error,
                    media_variant_id::text AS "variantId" FROM jobs
               WHERE NOT payload ? 'retiredReason' ORDER BY updated_at DESC,job_id DESC LIMIT 100"""
        ).fetchall()
        windows = db.execute("""
            WITH history AS (SELECT coalesce(p.scope,t.scope) scope, coalesce(p.provider,t.provider) provider,
                coalesce(p.target,t.target) target, coalesce(p.mode,t.mode) mode, t.job_id::text AS "jobId",
                coalesce(p.state,t.job_state) state, t.job_state AS "jobState",t.last_error_code error,
                coalesce(p.pages,0) pages, coalesce(p.requested_from,t.requested_from) AS "requestedFrom",
                coalesce(p.requested_until,t.requested_until) AS "requestedUntil",
                p.observed_from AS "observedFrom",p.observed_until AS "observedUntil",
                greatest(p.updated_at,t.updated_at) AS "updatedAt"
            FROM source_progress p FULL JOIN collection_tasks t USING(scope)
            WHERE NOT EXISTS (SELECT FROM jobs j WHERE j.job_id=t.job_id AND j.payload ? 'retiredReason'))
            SELECT * FROM history WHERE "jobState" IS NOT NULL AND "jobState"<>'succeeded'
            UNION ALL (SELECT * FROM history WHERE "jobState" IS NULL OR "jobState"='succeeded'
                       ORDER BY "updatedAt" DESC,scope LIMIT 100)
            ORDER BY "updatedAt" DESC,scope""").fetchall()
        for entry in windows:
            for key in (
                "requestedFrom",
                "requestedUntil",
                "observedFrom",
                "observedUntil",
                "updatedAt",
            ):
                if entry[key] is not None:
                    entry[key] = entry[key].isoformat()
        return {
            **totals,
            "jobs": jobs,
            "targets": targets,
            "coverage": windows,
            "paidSearchConfigured": bool(os.getenv("TWITTERAPI_IO_KEY", "").strip()),
        }


@app.post("/api/backfill")
def request_backfill():
    data = body()
    if data.get("confirmPaid") is not True:
        raise ValueError("请先确认使用付费历史搜索。")
    if not os.getenv("TWITTERAPI_IO_KEY", "").strip():
        return jsonify(error="尚未配置 TwitterAPI.io 密钥。"), 409
    name = handle(str(data.get("handle", "")).strip().removeprefix("@")).lower()
    days = []
    for field in ("since", "until"):
        value = data.get(field)
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError("日期格式应为 YYYY-MM-DD。")
        days.append(date.fromisoformat(value))
    if days[0] >= days[1]:
        raise ValueError("结束日期须晚于开始日期。")
    key = f"{name}:{days[0]}:{days[1]}"
    window = [int(datetime.combine(d, time.min, timezone.utc).timestamp()) for d in days]
    with connect() as db:
        guard(db)
        queue(
            db,
            "window",
            key,
            {
                "handle": name,
                "source": "twitterapi",
                "window": window,
                "scope": "window:" + key,
            },
        )
        job = db.execute(
            "SELECT job_id::text id,state FROM jobs WHERE job_type='window' AND dedupe_key=%s",
            (key,),
        ).fetchone()
    return job, 202


@app.post("/api/jobs/retry-pending")
def retry_pending():
    if body():
        raise ValueError("批量重试不接受指定任务或权限参数。")
    with connect() as db:
        return {"queued": bulk_retry.retry_pending(db)}, 202


@app.post("/api/jobs/force-run")
def promote_jobs():
    with connect() as db:
        result = force_run.force_run(db, body())
        return result, 409 if "error" in result else 202


@app.post("/api/jobs/<int:jid>/retry")
def retry(jid):
    data = request.get_json(silent=True)
    confirmed = isinstance(data, dict) and data.keys() == {"confirm"} and data["confirm"] is True
    with connect() as db:
        guard(db)
        if not prepare_export_retry(db, jid, confirmed=confirmed):
            return jsonify(error="请在离线包页面重新选择作者并确认生成。"), 409
        if not crawl.retry_job(db, jid):
            return jsonify(error="无法重试，请检查任务状态和排除记录。"), 409
        return {"queued": str(jid)}


@app.get("/api/polls")
def polls():
    values = request.args.getlist("ids")
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,31}(?:,[1-9][0-9]{0,31}){0,31}", values[0]):
        raise ValueError("请提供 1 至 32 个有效的帖子编号。")
    ids = sorted(set(values[0].split(",")))
    with reader_connection() as db:
        return {"polls": reader.polls(db, ids)}


@app.get("/api/media-issues")
def media_issues():
    # Admin-only diagnostic history. Normal readers get only their own visible attachment states.
    cursor = request.args.get("before", str(2**63 - 1))
    if not re.fullmatch(r"[1-9][0-9]{0,18}", cursor) or int(cursor) >= 2**63:
        raise ValueError("无效的媒体进度位置。")
    with reader_connection() as db:
        return media_progress.page(db, reader.VISIBLE_LINK, int(cursor))


@app.get("/api/media-status")
def media_status():
    values = request.args.getlist("ids")
    if len(values) != 1 or not re.fullmatch(r"[1-9][0-9]{0,18}(?:,[1-9][0-9]{0,18}){0,63}", values[0]):
        raise ValueError("请提供 1 至 64 个有效的媒体编号。")
    ids = sorted({int(value) for value in values[0].split(",")})
    if ids[-1] > 2**63 - 1:
        raise ValueError("媒体编号超出范围。")
    with reader_connection() as db:
        return {"media": reader.media_status(db, ids)}


@app.get("/api/media/<int:vid>")
def media(vid):
    with reader_connection() as db:
        r = readable(db, vid)
    if not r:
        abort(404)
    if (
        request.args.get("signed") == "1"
        and request.args.get("proxy") != "1"
        and (url := signed_url(r, member=bool(g.member), method=request.method))
    ):
        return Response(status=307, headers={"Location": url})
    return serve_bytes(r["size_bytes"], r["content_type"], lambda start, end: open_object(r, start, end))


if __name__ == "__main__":
    migrate()
    site_auth.prepare()
    recover_exclusions()
    serve(
        app,
        host="127.0.0.1",
        port=int(os.getenv("ARCHIVE_API_PORT", "8810")),
        threads=8, connection_limit=512, asyncore_use_poll=True,
        clear_untrusted_proxy_headers=False,
    )

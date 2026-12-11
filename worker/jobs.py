import os
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from psycopg.types.json import Jsonb

from .database import ROOT, connect, migrate
from .export_jobs import build_export, reap_exports
from .ingest import guard, ingest_page, queue
from .media import (
    UpstreamError,
    collect_replica,
    download,
    publish_file,
    reap_uploads,
    variant_info,
)
from .sources import PartialPage, fetch_page, resolve_account


class LostLease(Exception):
    pass


def fence(db, j, *, lock=True):
    if (
        j["state"] != "leased"
        or not db.execute(
            """SELECT 1 FROM jobs WHERE job_id=%s AND state='leased'
        AND lease_token=%s AND lease_owner=%s AND lease_until>clock_timestamp()"""
            + (" FOR UPDATE" if lock else ""),
            (j["job_id"], j["lease_token"], j["lease_owner"]),
        ).fetchone()
    ):
        raise LostLease()


def claim(db):
    db.execute("""UPDATE jobs SET state='dead_letter',lease_owner=NULL,lease_until=NULL,last_error_code='lease_expired'
                  WHERE state='leased' AND lease_until<now() AND attempts>=max_attempts""")
    return db.execute(
        """WITH candidate AS (
        SELECT job_id FROM jobs WHERE attempts<max_attempts AND
          ((state='ready' AND run_after<=now()) OR (state='leased' AND lease_until<now()))
        ORDER BY CASE WHEN job_type IN ('download','gc') THEN 0 ELSE 1 END,priority,run_after,job_id
        FOR UPDATE SKIP LOCKED LIMIT 1)
        UPDATE jobs j SET state='leased',lease_token=lease_token+1,lease_until=now()+interval '15 minutes',
          lease_owner=%s,attempts=attempts+1,updated_at=now()
        FROM candidate c WHERE j.job_id=c.job_id RETURNING j.*""",
        (uuid.uuid4().hex,),
    ).fetchone()


def renew(db, j):
    result = db.execute(
        """UPDATE jobs SET lease_until=clock_timestamp()+interval '15 minutes' WHERE job_id=%s
        AND state='leased' AND lease_token=%s AND lease_owner=%s AND lease_until>clock_timestamp() RETURNING job_id""",
        (j["job_id"], j["lease_token"], j["lease_owner"]),
    ).fetchone()
    return bool(result)


@contextmanager
def heartbeat(job):
    stop = threading.Event()

    def keep_alive():
        while not stop.wait(60):
            try:
                with connect() as conn:
                    if not renew(conn, job):
                        return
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


def release(db, j, state, delay=0, error=None, reset=False):
    fence(db, j)
    db.execute(
        """UPDATE jobs SET state=%s,lease_owner=NULL,lease_until=NULL,run_after=now()+make_interval(secs=>%s),
                  attempts=CASE WHEN %s THEN 0 ELSE attempts END,last_error_code=%s,updated_at=now()
                  WHERE job_id=%s""",
        (state, delay, reset, error, j["job_id"]),
    )
    handle = j["payload"].get("handle")
    if handle and j["job_type"] == "timeline" and not j["payload"].get("backlog"):
        target_state = {"ready": "syncing", "succeeded": "waiting"}.get(state, state)
        db.execute(
            """UPDATE targets SET state=%s,last_success=CASE WHEN %s THEN now() ELSE last_success END,
                      next_sync=CASE WHEN %s THEN now()+make_interval(secs=>%s) ELSE next_sync END WHERE handle=%s""",
            (
                target_state,
                state == "succeeded",
                state == "succeeded",
                max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))),
                handle,
            ),
        )


def schedule(db):
    guard(db)
    for target in db.execute(
        "SELECT * FROM targets WHERE state IN ('ready','waiting') AND next_sync<=now() FOR UPDATE"
    ).fetchall():
        run = uuid.uuid4().hex
        p = {
            "handle": target["handle"],
            "source": target["source"],
            "scope": run,
            "recent": bool(target["head_ids"]),
            "anchors": target["head_ids"],
            "userId": target["user_id"],
        }
        queue(db, "timeline", run, p)
        db.execute("UPDATE targets SET state='syncing' WHERE handle=%s", (target["handle"],))


def record_progress(db, scope, payload, mode, items, cursor, seen, state, pages):
    times = []
    main = [item for item in items if not item.get("_context")]
    excluded = {
        r["post_id"]
        for r in db.execute(
            "SELECT post_id FROM exclusions WHERE post_id=ANY(%s)", ([item["id"] for item in main],)
        )
    }
    for item in main:
        stamp = item.get("eventAt") or (item.get("createdAt") if item.get("kind") != "repost" else None)
        if stamp and item["id"] not in excluded:
            times.append(datetime.fromisoformat(stamp))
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
            min(times, default=None),
            max(times, default=None),
        ),
    )


def collect_page(db, j):
    p = j["payload"]
    scope = p.get("scope", str(j["job_id"])) + ":" + p.get("source", "fxembed")
    progress = db.execute("SELECT * FROM source_progress WHERE scope=%s", (scope,)).fetchone() or {}
    mode = j["job_type"]
    if (
        mode == "status"
        and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (p["id"],)).fetchone()
    ):
        release(db, j, "succeeded")
        return
    target = p["id"] if mode == "status" else p["handle"]
    uid = p.get("userId")
    if mode == "timeline":
        tracked = db.execute("SELECT user_id FROM targets WHERE handle=%s", (target,)).fetchone()
        if tracked:
            uid = tracked["user_id"] or resolve_account(p["source"], target)
        if uid:
            target = "id:" + uid
    try:
        items, cursor = fetch_page(p["source"], mode, target, progress.get("cursor"), p.get("window"))
    except PartialPage as exc:
        guard(db)
        fence(db, j)
        failures = 0
        for sha, pid, record, reason in exc.failures:
            if pid and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
                continue
            failures += 1
            db.execute(
                """INSERT INTO parse_failures(scope,provider,record_hash,post_id,body,error_code)
                          VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (scope, p["source"], sha, pid, Jsonb(record) if record is not None else None, reason),
            )
        if failures:
            ingest_page(db, {"posts": exc.items}, p["source"])
            record_progress(
                db,
                scope,
                p,
                mode,
                exc.items,
                progress.get("cursor"),
                progress.get("seen", []),
                "unparsed_records",
                progress.get("pages", 0),
            )
            release(db, j, "paused", error="unparsed_records")
            return
        items, cursor = exc.items, exc.cursor
    guard(db)
    fence(db, j)
    if mode == "timeline" and uid:
        db.execute(
            "UPDATE targets SET user_id=%s WHERE handle=%s AND user_id IS NULL", (uid, p["handle"])
        )
    if mode == "status" and p.get("mark"):
        for item in items:
            if item["id"] == p["id"]:
                item[p["mark"]] = True
    ingest_page(db, {"posts": items}, p["source"])
    seen = list(progress.get("seen", []))
    pages = progress.get("pages", 0) + 1
    cycle = bool(cursor and cursor in seen)
    if cursor and not cycle:
        seen.append(cursor)
    budget = max(1, int(os.getenv("ARCHIVE_PAGES_PER_RUN", "25")))
    at_limit = bool(cursor and pages % budget == 0)
    events = [i.get("eventId") or i["id"] for i in items if not i.get("_context")]
    if mode == "timeline" and pages == 1 and events and not p.get("backlog"):
        db.execute("UPDATE targets SET head_ids=%s WHERE handle=%s", (events[:6], p["handle"]))
    remaining = set(p.get("anchors", [])) - set(events)
    recent_end = p.get("recent") and bool(p.get("anchors")) and not remaining and pages >= 2
    if recent_end:
        at_limit = False
    if p.get("recent") and p.get("anchors") and not recent_end:
        # Keep one previous anchor on a first-page match to avoid a lone pin
        # ending a scan before the next page. Seeing no more anchors is safe
        # once all anchors matched on that first page and a second page was read.
        p = {**p, "anchors": sorted(remaining), "matchedAnchors": not remaining}
    if p.get("matchedAnchors") and pages >= 2 and not remaining:
        recent_end = True
        at_limit = False
    if mode == "timeline":
        db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
    state = (
        "repeated_cursor"
        if cycle
        else (
            "page_budget"
            if at_limit
            else ("recent_scan" if recent_end else ("in_progress" if cursor else "endpoint_exhausted"))
        )
    )
    record_progress(db, scope, p, mode, items, cursor, seen, state, pages)
    if cycle or at_limit:
        release(db, j, "paused", error=state)
        if mode == "timeline" and at_limit and not p.get("backlog"):
            db.execute(
                "UPDATE jobs SET payload=%s WHERE job_id=%s",
                (Jsonb({**p, "backlog": True}), j["job_id"]),
            )
            db.execute(
                "UPDATE targets SET state='waiting',next_sync=now()+make_interval(secs=>%s) WHERE handle=%s",
                (max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))), p["handle"]),
            )
    elif not cursor or recent_end:
        release(db, j, "succeeded")
    else:
        release(db, j, "ready", delay=max(1, int(os.getenv("ARCHIVE_PAGE_INTERVAL", "6"))), reset=True)


def process(db, j):
    if j["state"] != "leased":
        raise LostLease()
    kind = j["job_type"]
    if kind in ("timeline", "status", "window"):
        collect_page(db, j)
        return
    if kind == "reading_export":
        with heartbeat(j):
            build_export(db, j, validate_lease=lambda: fence(db, j, lock=False))
    elif kind == "gc":
        guard(db)
        fence(db, j)
        collect_replica(db, j["payload"]["replica"])
    elif kind == "download":
        vid = j["media_variant_id"]
        v = variant_info(db, vid)
        if v and v["source_url"] and v["state"] != "verified":
            db.commit()
            spool = ROOT / ".state" / "spool"
            spool.mkdir(mode=0o700, parents=True, exist_ok=True)
            with heartbeat(j), tempfile.NamedTemporaryFile(dir=spool, suffix=".part") as temp:
                path = Path(temp.name)
                download(v["source_url"], path)
                publish_file(db, vid, path, durable=True, validate_lease=lambda c: fence(c, j))
        guard(db)
    else:
        raise ValueError("Unsupported job type")
    release(db, j, "succeeded")


def handle_failure(db, j, exc):
    guard(db)
    fence(db, j)
    status = exc.status if isinstance(exc, UpstreamError) else None
    error = f"http_{status}" if status else type(exc).__name__
    delay = max(min(3600, 15 * 2 ** min(j["attempts"], 8)), getattr(exc, "retry_after", 0))
    if status in (401, 402, 403, 404, 410, 429) or isinstance(exc, (ValueError, KeyError)):
        release(db, j, "paused", delay, error)
    elif (
        status
        and status >= 500
        and j["attempts"] >= 2
        and j["job_type"] in ("timeline", "status")
        and j["payload"].get("source") == "fxembed"
        and os.getenv("TWITTERAPI_IO_KEY")
        and os.getenv("ARCHIVE_ENABLE_PAID_FALLBACK") == "1"
    ):
        p = {**j["payload"], "source": "twitterapi"}
        db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
        release(db, j, "ready", delay, "provider_fallback", True)
    else:
        release(db, j, "dead_letter" if j["attempts"] >= j["max_attempts"] else "ready", delay, error)
    if j["media_variant_id"]:
        db.execute(
            "UPDATE media_variants SET state='failed',last_error_code=%s WHERE variant_id=%s AND state<>'verified'",
            (error, j["media_variant_id"]),
        )


def tick():
    with connect() as db:
        schedule(db)
        reap_uploads(db)
        reap_exports(db)
        j = claim(db)
    if not j:
        return False
    try:
        with connect() as db:
            process(db, j)
    except LostLease:
        pass
    except Exception as exc:
        try:
            with connect() as db:
                handle_failure(db, j, exc)
        except LostLease:
            pass
    return True


def main():
    from .backup import recover_exclusions

    migrate()
    recover_exclusions()
    while True:
        if not tick():
            time.sleep(3)


if __name__ == "__main__":
    main()

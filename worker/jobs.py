import os
import tempfile
import threading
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
from .sources import (
    Conversation,
    PartialPage,
    SourceError,
    anchored_page,
    fetch_page,
    public_profile,
    resolve_account,
    resolve_anchor,
)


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


def claim(db, *, lane="all"):
    db.execute("""UPDATE jobs SET state='dead_letter',lease_owner=NULL,lease_until=NULL,last_error_code='lease_expired'
                  WHERE state='leased' AND lease_until<now() AND attempts>=max_attempts""")
    return db.execute(
        """WITH candidate AS (
        SELECT job_id FROM jobs WHERE attempts<max_attempts AND
          ((state='ready' AND run_after<=now()) OR (state='leased' AND lease_until<now()))
          AND (%s::text='all' OR (job_type='download')=(%s::text='download'))
          AND NOT EXISTS (SELECT FROM provider_cooldowns WHERE provider=jobs.payload->>'source'
                          AND retry_at>now())
        ORDER BY CASE WHEN job_type IN ('download','gc') THEN 0 ELSE 1 END,priority,run_after,job_id
        FOR UPDATE SKIP LOCKED LIMIT 1)
        UPDATE jobs j SET state='leased',lease_token=lease_token+1,lease_until=now()+interval '15 minutes',
          lease_owner=%s,attempts=attempts+1,updated_at=now()
        FROM candidate c WHERE j.job_id=c.job_id RETURNING j.*""",
        (lane, lane, uuid.uuid4().hex),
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
        if target["source"] == "fxembed" and target["user_id"]:
            previous = db.execute(
                """SELECT payload->>'headRoute' AS route FROM jobs
                   WHERE job_type='timeline' AND state='succeeded'
                   AND payload->>'handle'=%s AND payload->>'anchorUserId'=%s
                   ORDER BY job_id DESC LIMIT 1""",
                (target["handle"], target["user_id"]),
            ).fetchone()
            if previous:
                p.update(anchorUserId=target["user_id"], headRoute=previous["route"])
        queue(db, "timeline", run, p)
        db.execute("UPDATE targets SET state='syncing' WHERE handle=%s", (target["handle"],))


def record_progress(db, scope, payload, mode, items, cursor, seen, state, pages):
    times = []
    main = [item for item in items if not item.get("_context")]
    excluded = {
        r["post_id"]
        for r in db.execute(
            "SELECT post_id FROM exclusions WHERE post_id=ANY(%s)",
            ([item["id"] for item in main],),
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


def capture_replies(db, scope, target, conversation, progress, items, cursor, *, incomplete=False):
    """Keep distinct reply IDs across pages and count only records retained locally."""
    previous = set(progress.get("reply_ids") or [])
    direct = set(progress.get("direct_reply_ids") or [])
    excluded = {
        r["post_id"]
        for r in db.execute(
            "SELECT post_id FROM exclusions WHERE post_id=ANY(%s)",
            (list(conversation.replies),),
        )
    }
    new = conversation.replies.keys() - previous - excluded
    direct.update(pid for pid in new if conversation.replies[pid] == target)
    archived = previous | new
    # FxEmbed can return empty pages with an endless series of fresh cursors.
    if progress.get("cursor") and not new and not incomplete:
        cursor = None
    # Keep the first observation of each reply and the original focal post.
    seen = previous | ({target} if progress.get("endpoint") else set())
    unique = []
    for item in items:
        if item["id"] not in seen:
            unique.append(item)
            seen.add(item["id"])
    ingest_page(db, {"posts": unique}, "fxembed", endpoint=conversation.endpoint)
    reported = progress.get("reported_replies")
    if reported is None:
        reported = conversation.reported
    if not conversation.has_replies:
        state = "status_only"
    elif cursor or incomplete or (reported is not None and len(direct) < reported):
        state = "partial"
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
    supplement = bool(
        conversation.has_replies
        and conversation.ranking == "likes"
        and not cursor
        and not incomplete
        and reported is not None
        and len(direct) < reported
    )
    return cursor, supplement


def mark_reply_context(items, uid):
    """The flat with_replies feed can include ancestors by other authors."""
    rows = [item for item in items if not item.get("_context")]
    by_id = {item["id"]: item for item in rows}
    parents = [
        item["replyTo"]
        for item in rows
        if (item.get("owner") or item["author"])["id"] == uid and item.get("replyTo")
    ]
    related = set()
    while parents:
        pid = parents.pop()
        if pid in related or pid not in by_id:
            continue
        related.add(pid)
        if parent := by_id[pid].get("replyTo"):
            parents.append(parent)
    for item in rows:
        if item["id"] in related and not item.get("owner") and item["author"]["id"] != uid:
            item["_context"] = True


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
    verify_owner = False
    anchored = (
        mode == "timeline"
        and p["source"] == "fxembed"
        and bool(p.get("anchorPostId") or p.get("anchorUserId"))
    )
    anchor_items = []
    route = None
    if mode == "timeline":
        tracked = db.execute("SELECT user_id FROM targets WHERE handle=%s", (target,)).fetchone()
        if anchored:
            if not tracked:
                raise SourceError("Missing tracked account")
            uid = tracked["user_id"]
            if p.get("anchorUserId"):
                if not uid or uid != p["anchorUserId"]:
                    raise SourceError("Account identity changed")
            else:
                pid = p["anchorPostId"]
                if db.execute("SELECT FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
                    raise SourceError("Excluded account anchor")
                uid, anchor_items = resolve_anchor(target, pid, uid)
                p = {**p, "anchorUserId": uid}
        elif tracked:
            try:
                uid = tracked["user_id"]
                if p["source"] == "fxembed":
                    if not uid:
                        profile = public_profile(target)
                        uid = profile["id"]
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
                        p = {**p, "anchorUserId": uid}
                else:
                    uid = uid or resolve_account(p["source"], target)
            except UpstreamError as exc:
                if p["source"] != "fxembed" or exc.status != 404 or exc.retry_after:
                    raise
                verify_owner = True
        if uid:
            target = "id:" + uid
    conversation = (
        Conversation(p.get("ranking", "likes"), previous=set(progress.get("reply_ids") or []))
        if mode == "status" and p["source"] == "fxembed"
        else None
    )
    failed = []
    try:
        if anchored:
            items, cursor, route = anchored_page(uid, progress.get("cursor"), p.get("profileRoute"))
        else:
            items, cursor = fetch_page(
                p["source"],
                mode,
                target,
                progress.get("cursor"),
                p.get("window"),
                conversation=conversation,
            )
    except PartialPage as exc:
        items, cursor, failed, route = exc.items, exc.cursor, exc.failures, exc.profile
    guard(db)
    fence(db, j)
    if (
        mode == "status"
        and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (target,)).fetchone()
    ):
        release(db, j, "succeeded")
        return
    if mode == "timeline":
        # Old checkpoint jobs can use a numeric ID without an anchor. Apply
        # the same identity check before both normal and partial-page writes.
        if not uid:
            owners = [item.get("owner") or item["author"] for item in items if not item.get("_context")]
            matching = {o["id"] for o in owners if (o.get("handle") or "").lower() == target.lower()}
            if verify_owner or any(o.get("handle") for o in owners):
                if len(matching) != 1:
                    raise SourceError("Timeline owner could not be verified")
                uid = matching.pop()
            elif len({o["id"] for o in owners}) > 1:
                raise SourceError("Unexpected timeline owner")
        if uid:
            if route in (None, "replies"):
                mark_reply_context(items, uid)
            for item in items:
                if not item.get("_context") and (item.get("owner") or item["author"])["id"] != uid:
                    raise SourceError("Unexpected timeline owner")
    if conversation:
        # Exclusions may have changed while the network request was in flight.
        progress = db.execute("SELECT * FROM source_progress WHERE scope=%s", (scope,)).fetchone() or {}
    if anchored:
        if (
            anchor_items
            and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (p["anchorPostId"],)).fetchone()
        ):
            raise SourceError("Excluded account anchor")
        subject = db.execute(
            "SELECT user_id FROM targets WHERE handle=%s FOR UPDATE", (p["handle"],)
        ).fetchone()
        if not subject or subject["user_id"] not in (None, uid):
            raise SourceError("Account identity changed")
    if failed:
        failures = 0
        for sha, pid, record, reason in failed:
            if pid and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (pid,)).fetchone():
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
                    incomplete=True,
                )
            else:
                ingest_page(db, {"posts": items}, p["source"])
            release(db, j, "paused", error="unparsed_records")
            return
    if anchored:
        if not p.get("profileRoute"):
            # A media head cannot bound a newly recovered status history (or vice versa).
            p["recheckPartial"] = route in ("statuses", "media") and p.get("headRoute") not in (
                "statuses",
                "media",
            )
            if route != p.get("headRoute"):
                p.update(recent=False, anchors=[])
            p["headRoute"] = route
        p = {**p, "profileRoute": route}
        if route != "media":
            p["listedStatuses"] = True
        if anchor_items and not any(x["id"] == p["anchorPostId"] for x in items):
            # The seed is archived even when the media listing contains no text posts.
            ingest_page(
                db,
                {"posts": anchor_items},
                "fxembed",
                endpoint="fxembed-profile-anchor",
            )
    if mode == "timeline" and uid:
        db.execute(
            "UPDATE targets SET user_id=%s WHERE handle=%s AND user_id IS NULL",
            (uid, p["handle"]),
        )
    if mode == "status" and p.get("mark"):
        for item in items:
            if item["id"] == p["id"]:
                item[p["mark"]] = True
    supplement = False
    if conversation:
        db.execute(
            "INSERT INTO source_progress(scope,state) VALUES (%s,'in_progress') ON CONFLICT DO NOTHING",
            (scope,),
        )
        cursor, supplement = capture_replies(db, scope, target, conversation, progress, items, cursor)
        if supplement:
            p = {**p, "ranking": "recency"}
            db.execute("UPDATE jobs SET payload=%s WHERE job_id=%s", (Jsonb(p), j["job_id"]))
    elif anchored:
        endpoint = "fxembed-v2-profile-" + route
        ingest_page(db, {"posts": items}, "fxembed", endpoint=endpoint)
        # A cursor alone does not prove progress. Public feeds can keep issuing
        # fresh cursors on empty tail pages. Allow one gap before stopping.
        p["emptyPages"] = 0 if items else p.get("emptyPages", 0) + 1
        # Some profile endpoints return an empty tail with the *same* cursor.
        # There is nowhere to advance. A non-empty repeated page or a cycle
        # to an earlier cursor still needs review, never claim it as the end.
        if p["emptyPages"] >= 2 or (not items and cursor and cursor == progress.get("cursor")):
            cursor = None
        if not cursor and route != "media" and not p.get("recent"):
            supplement = True
            p.update(profileRoute="media", emptyPages=0)
    else:
        ingest_page(db, {"posts": items}, p["source"])
    seen = [] if supplement else list(progress.get("seen", []))
    pages = progress.get("pages", 0) + 1
    cycle = bool(cursor and cursor in seen)
    if cursor and not cycle:
        seen.append(cursor)
    budget = max(1, int(os.getenv("ARCHIVE_PAGES_PER_RUN", "25")))
    more = bool(cursor or supplement)
    at_limit = more and pages % budget == 0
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
            else ("recent_scan" if recent_end else ("in_progress" if more else "endpoint_exhausted"))
        )
    )
    if anchored and state in ("endpoint_exhausted", "recent_scan"):
        if not p.get("listedStatuses"):
            state = "media_only"
        elif p.get("headRoute") == "statuses":
            state = "posts_only"
    record_progress(db, scope, p, mode, items, cursor, seen, state, pages)
    if anchored:
        db.execute("UPDATE source_progress SET endpoint=%s WHERE scope=%s", (endpoint, scope))
    if cycle or at_limit:
        release(db, j, "paused", error=state)
        if mode == "timeline" and at_limit and p.get("recent") and not p.get("backlog"):
            db.execute(
                "UPDATE jobs SET payload=%s WHERE job_id=%s",
                (Jsonb({**p, "backlog": True}), j["job_id"]),
            )
            db.execute(
                "UPDATE targets SET state='waiting',next_sync=now()+make_interval(secs=>%s) WHERE handle=%s",
                (max(60, int(os.getenv("ARCHIVE_SYNC_SECONDS", "3600"))), p["handle"]),
            )
    elif not more or recent_end:
        release(db, j, "succeeded")
        if anchored and p.get("recheckPartial") and not p.get("backlog"):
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
            delay=max(1, int(os.getenv("ARCHIVE_PAGE_INTERVAL", "6"))),
            reset=True,
        )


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
            with (
                heartbeat(j),
                tempfile.NamedTemporaryFile(dir=spool, suffix=".part") as temp,
            ):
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
    delay = max(min(3600, 15 * 2 ** min(j["attempts"], 8)), getattr(exc, "retry_after", 0))
    if (status == 429 or getattr(exc, "retry_after", 0)) and j["payload"].get("source"):
        db.execute(
            """INSERT INTO provider_cooldowns VALUES (%s,now()+make_interval(secs=>%s))
               ON CONFLICT(provider) DO UPDATE SET retry_at=greatest(provider_cooldowns.retry_at,excluded.retry_at)""",
            (j["payload"]["source"], delay),
        )
    if status in (401, 402, 403, 404, 410, 429) or isinstance(exc, (ValueError, KeyError)):
        release(db, j, "paused", delay, error)
    elif (
        status
        and status >= 500
        and not saved_status
        and not j["payload"].get("anchorPostId")
        and not j["payload"].get("anchorUserId")
        and not getattr(exc, "retry_after", 0)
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
        release(
            db,
            j,
            "dead_letter" if j["attempts"] >= j["max_attempts"] else "ready",
            delay,
            error,
        )
    if j["media_variant_id"]:
        db.execute(
            "UPDATE media_variants SET state='failed',last_error_code=%s WHERE variant_id=%s AND state<>'verified'",
            (error, j["media_variant_id"]),
        )


def tick(*, lane="all"):
    with connect() as db:
        if lane != "download":
            schedule(db)
            reap_uploads(db)
            reap_exports(db)
        j = claim(db, lane=lane)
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


def run_queue(lane, stopped):
    # Only one scheduler talks to timeline providers. Independent download
    # workers use their own DB connections and never consume provider jobs.
    try:
        while not stopped.is_set():
            if not tick(lane=lane):
                stopped.wait(3)
    finally:
        stopped.set()


def main():
    from .backup import recover_exclusions

    migrate()
    recover_exclusions()
    count = max(0, min(4, int(os.getenv("ARCHIVE_MEDIA_WORKERS", "0"))))
    stopped = threading.Event()
    pool = [
        threading.Thread(target=run_queue, args=("download", stopped), daemon=True)
        for _ in range(count)
    ]
    for thread in pool:
        thread.start()
    run_queue("source" if pool else "all", stopped)
    if pool:
        raise RuntimeError("Media worker stopped unexpectedly")


if __name__ == "__main__":
    main()

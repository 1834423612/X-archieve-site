"""Portable logical backup with verified bytes and a separately retained deletion journal."""

import contextlib
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path

from psycopg.types.json import Jsonb

from .capture_plan import policies
from .evidence import EVIDENCE_SOURCES
from .fx_profile import snapshot_profile
from .ingest import (
    clean_author,
    guard,
    identifier,
    ingest_page,
    timestamp,
    upsert_author,
)
from .journal import apply_exclusions, restore_decisions, retain_restored_decisions
from .journal import apply_journal as apply_journal
from .journal import recover_exclusions as recover_exclusions
from .journal import remember as remember
from .media import CHUNK, open_object, publish_file

BASE_FILES = ("posts", "marks", "rules", "exclusions", "media")
V2_FILES = ("profiles", "relations", "authors", "targets", "progress", "tasks")
EXTRA_FILES = (*V2_FILES, "parseFailures", "versionTimes")
SOURCE_FILES = ("remoteAccounts", "remotePosts", "profilePins", "privateLinks")
FXEMBED_ENDPOINTS = (
    "fxembed-session",
    "fxembed-v2-conversation",
    "fxembed-v2-status",
    "fxembed-v1-status",
    "fxembed-profile-anchor",
    "fxembed-v2-profile-replies",
    "fxembed-v2-profile-statuses",
    "fxembed-v2-profile-media",
)


def check_endpoint(provider, endpoint):
    # Legacy captures can omit the endpoint or store the provider itself.
    if endpoint is None or (endpoint == provider and (provider == "restore" or provider in EVIDENCE_SOURCES)):
        return
    if provider == "fxembed" and endpoint in FXEMBED_ENDPOINTS:
        return
    raise ValueError("Invalid endpoint in archive")


def archive_files(manifest):
    if manifest["format"] == 3:
        # Older format 3 bundles predate source observations.
        files = (*BASE_FILES, *EXTRA_FILES, *(f for f in SOURCE_FILES if f in manifest["metadata"]))
    elif manifest["format"] == 2:
        files = (
            *BASE_FILES,
            *V2_FILES,
            *(name for name in ("parseFailures",) if name in manifest["metadata"]),
        )
    else:
        files = (*BASE_FILES, *(f for f in EXTRA_FILES if f in manifest["metadata"]))
    return files


def lines(archive, name, rows):
    with archive.open(name, "w", force_zip64=True) as stream:
        for row in rows:
            stream.write(
                json.dumps(
                    row,
                    ensure_ascii=False,
                    separators=(",", ":"),
                    default=lambda value: value.isoformat(),
                ).encode()
                + b"\n"
            )


def export_bundle(db, path, database_dump=False):
    guard(db)
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".archive-", suffix=".tmp") as temp:
        with zipfile.ZipFile(temp, "w", allowZip64=True) as archive:
            lines(
                archive,
                "posts.jsonl",
                (
                    r["body"]
                    for r in db.execute("""SELECT CASE WHEN s.post_id IS NULL THEN c.body ELSE
                c.body || jsonb_build_object('_evidence',s.body,'_provider',s.provider,'_endpoint',r.endpoint_name)
                END AS body FROM captured_items c JOIN raw_responses r USING(response_id)
                LEFT JOIN source_records s USING(response_id,ordinal) ORDER BY c.response_id,c.ordinal""")
                ),
            )
            lines(
                archive,
                "versionTimes.jsonl",
                db.execute(
                    "SELECT post_id,content_sha256,observed_at FROM post_versions ORDER BY version_id"
                ),
            )
            lines(archive, "marks.jsonl", db.execute("SELECT * FROM marks ORDER BY post_id"))
            lines(
                archive,
                "exclusions.jsonl",
                db.execute("SELECT post_id,fingerprints FROM exclusions ORDER BY post_id"),
            )
            lines(
                archive,
                "relations.jsonl",
                db.execute(
                    """SELECT r.source_post_id,r.target_post_id,r.relation_type,l.evidence AS spam_evidence
                       FROM post_relations r LEFT JOIN reply_labels l
                         ON l.post_id=r.source_post_id AND l.parent_id=r.target_post_id
                        AND l.relation_type=r.relation_type
                       ORDER BY source_post_id,target_post_id"""
                ),
            )
            lines(
                archive, "rules.jsonl", db.execute("SELECT * FROM media_rules ORDER BY user_id,sha256")
            )
            records = db.execute("""SELECT pv.post_id,pv.content_sha256,s.role,s.slot_index,v.object_sha256 sha FROM post_versions pv
             JOIN media_slots s ON s.post_version_id=pv.version_id JOIN media_variants v USING(slot_id)
             WHERE v.state='verified' ORDER BY pv.post_id,pv.version_id,s.slot_index""")
            lines(archive, "media.jsonl", records)
            lines(
                archive,
                "profiles.jsonl",
                db.execute("""SELECT user_id,role,a.source_url,v.object_sha256 sha FROM profile_assets a
                  JOIN media_variants v USING(slot_id) WHERE v.state='verified'"""),
            )
            lines(
                archive,
                "authors.jsonl",
                db.execute("""SELECT u.user_id id,u.handle,u.display_name name,u.biography bio,
                u.raw_profile,u.observed_at,
                u.private_profile OR r.endpoint_name IN ('fxembed-session','fxembed-session-profile') AS private_profile,
                changes.edits,
                (SELECT source_url FROM profile_assets a JOIN media_slots s USING(slot_id) WHERE s.user_snapshot_id=u.snapshot_id AND a.role='avatar' LIMIT 1) avatar,
                (SELECT source_url FROM profile_assets a JOIN media_slots s USING(slot_id) WHERE s.user_snapshot_id=u.snapshot_id AND a.role='banner' LIMIT 1) banner
                FROM user_snapshots u JOIN raw_responses r USING(response_id)
                LEFT JOIN (
                  SELECT snapshot_id,jsonb_agg(jsonb_build_object(
                    'name',e.display_name,'bio',e.biography,
                    'private',e.private_profile OR rr.endpoint_name IN ('fxembed-session','fxembed-session-profile')
                  ) ORDER BY e.revision) AS edits
                  FROM user_snapshot_edits e JOIN user_snapshots s USING(snapshot_id)
                  JOIN raw_responses rr USING(response_id) GROUP BY snapshot_id
                ) changes USING(snapshot_id)
                ORDER BY u.snapshot_id"""),
            )
            lines(
                archive,
                "targets.jsonl",
                db.execute(
                    "SELECT handle,source,state,next_sync,last_success,user_id,head_ids,capture_policy FROM targets ORDER BY handle"
                ),
            )
            lines(archive, "progress.jsonl", db.execute("SELECT * FROM source_progress ORDER BY scope"))
            lines(archive, "remoteAccounts.jsonl", db.execute("SELECT * FROM remote_accounts ORDER BY handle"))
            lines(archive, "remotePosts.jsonl", db.execute("SELECT * FROM remote_posts ORDER BY post_id"))
            lines(archive, "profilePins.jsonl", db.execute("SELECT * FROM profile_pins ORDER BY user_id"))
            # Store only private ownership and event references, never job IDs,
            # cursors, site accounts, permissions or credentials. Private items
            # precede their events so upgraded legacy wrappers can be replayed.
            lines(
                archive,
                "privateLinks.jsonl",
                db.execute("""SELECT p.author_uid AS owner_id,i.post_id,NULL::text AS source_event_id,
                                    a.is_stub AS retired
                             FROM private_fx_items i JOIN private_fx_progress p USING(job_id)
                             JOIN posts a USING(post_id)
                             UNION
                             SELECT e.owner_user_id,e.displayed_post_id,e.source_event_id,false
                             FROM private_fx_reposts r JOIN timeline_events e USING(event_id)
                             ORDER BY owner_id,source_event_id NULLS FIRST,post_id"""),
            )
            lines(
                archive,
                "tasks.jsonl",
                db.execute("""SELECT job_type,dedupe_key,
                CASE WHEN payload ? 'scope' THEN payload ELSE payload || jsonb_build_object('scope',job_id::text) END payload,
                state,run_after,attempts,max_attempts,last_error_code
                FROM jobs WHERE job_type IN ('timeline','status','window') AND state<>'succeeded' ORDER BY job_id"""),
            )
            lines(
                archive,
                "parseFailures.jsonl",
                db.execute("SELECT * FROM parse_failures ORDER BY captured_at"),
            )
            objects = db.execute("""SELECT DISTINCT ON (o.sha256) r.*,o.size_bytes FROM objects o JOIN object_replicas r ON r.object_sha256=o.sha256
             WHERE r.state='verified' AND NOT r.retired AND EXISTS(SELECT 1 FROM media_variants v WHERE v.object_sha256=o.sha256)
             ORDER BY o.sha256,r.replica_id""")
            manifest = {"format": 3, "capturedAtNs": time.time_ns(), "objects": {}, "metadata": {}}
            manifest["authorHistory"] = True
            for r in objects:
                sha = r["object_sha256"]
                total = 0
                checksum = hashlib.sha256()
                with (
                    contextlib.closing(open_object(r)) as src,
                    archive.open("objects/" + sha, "w", force_zip64=True) as dst,
                ):
                    for chunk in iter(lambda: src.read(CHUNK), b""):
                        checksum.update(chunk)
                        total += len(chunk)
                        dst.write(chunk)
                if checksum.hexdigest() != sha or total != r["size_bytes"]:
                    raise ValueError("Stored media failed backup verification")
                manifest["objects"][sha] = total
            missing = db.execute("""SELECT 1 FROM media_variants v WHERE v.state='verified' AND NOT EXISTS
                (SELECT 1 FROM object_replicas r WHERE r.object_sha256=v.object_sha256 AND r.state='verified' AND NOT r.retired) LIMIT 1""").fetchone()
            if missing:
                raise ValueError("A verified attachment has no readable replica")
            if database_dump:
                from .backup_verify import add_database_dump

                add_database_dump(db, archive, manifest, path.parent)
            for name in (*BASE_FILES, *EXTRA_FILES, *SOURCE_FILES):
                with archive.open(name + ".jsonl") as stream:
                    manifest["metadata"][name] = hashlib.file_digest(stream, "sha256").hexdigest()
            archive.writestr("manifest.json", json.dumps(manifest))
        temp.flush()
        os.fsync(temp.fileno())
        os.link(temp.name, path)
    return {"objects": len(manifest["objects"])}


def _legacy_private_links(posts):
    # Earlier bundles carried the private endpoint only on rows with evidence.
    # Never infer private ownership from text, handles or unrelated local data.
    for row in posts:
        if row.get("_endpoint") != "fxembed-session":
            continue
        owner = row.get("owner") or row["author"]
        rid = row.get("eventId") if row.get("kind") == "repost" else None
        yield {
            "owner_id": owner["id"],
            "post_id": row["id"],
            "source_event_id": rid if rid != row["id"] else None,
            "retired": False,
        }


def _restore_private_links(db, rows):
    """Rebuild visibility from platform IDs, never from a saved job or authorization."""
    from .private_reposts import _upgrade

    owners = {}
    for row in rows:
        uid, pid = identifier(row["owner_id"]), identifier(row["post_id"])
        if not db.execute(
            """SELECT 1 FROM posts WHERE post_id=%s AND NOT is_stub
               AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=%s)""",
            (pid, pid),
        ).fetchone():
            continue
        if uid not in owners:
            # Both association tables require a progress FK. Reserve a negative
            # key under the archive guard, disjoint from all runnable jobs.
            owners[uid] = db.execute(
                """SELECT job_id FROM private_fx_progress WHERE author_uid=%s AND job_id<0 LIMIT 1""",
                (uid,),
            ).fetchone() or db.execute(
                """INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
                   SELECT least(0,min(job_id))-1,'timeline',%s,%s FROM private_fx_progress
                   RETURNING job_id""",
                (uid, uid),
            ).fetchone()
        jid = owners[uid]["job_id"]
        if row["source_event_id"] is None:
            db.execute(
                """INSERT INTO private_fx_items(job_id,post_id)
                   SELECT %s,post_id FROM posts WHERE post_id=%s AND author_user_id=%s
                   ON CONFLICT DO NOTHING""",
                (jid, pid, uid),
            )
            if row["retired"]:
                # Retire even when a newer deletion journal suppresses the
                # original. The old snapshot must never become the live post.
                db.execute(
                    """UPDATE posts SET is_stub=true,selected_version_id=NULL
                       WHERE post_id=%s AND author_user_id=%s""",
                    (pid, uid),
                )
            continue
        rid = identifier(row["source_event_id"])
        event = db.execute(
            """SELECT event_id,displayed_post_id FROM timeline_events
               WHERE owner_user_id=%s AND event_kind='repost' AND source_event_id=%s""",
            (uid, rid),
        ).fetchone()
        if not event or event["displayed_post_id"] not in (rid, pid):
            raise ValueError("Missing or conflicting private repost")
        if event["displayed_post_id"] != pid:
            # Replay saw the legacy wrapper first, so its dedupe key won.
            _upgrade(db, uid, {"eventId": rid, "id": pid})
        db.execute(
            """INSERT INTO private_fx_reposts(job_id,event_id)
               VALUES (%s,%s) ON CONFLICT DO NOTHING""",
            (jid, event["event_id"]),
        )


def restore_bundle(db, path, latest_journal):
    if not latest_journal.is_dir():
        raise ValueError("Supply the latest independent journal directory")
    guard(db)
    released = restore_decisions(db, latest_journal)
    with zipfile.ZipFile(path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        if manifest.get("format") not in (1, 2, 3) or len(set(archive.namelist())) != len(
            archive.namelist()
        ):
            raise ValueError("Invalid archive manifest")
        files = archive_files(manifest)
        for name in files:
            with archive.open(name + ".jsonl") as f:
                if hashlib.file_digest(f, "sha256").hexdigest() != manifest["metadata"].get(name):
                    raise ValueError("Invalid backup metadata checksum")

        def records(name):
            if name not in files:
                return
            with archive.open(name + ".jsonl") as f:
                for line in f:
                    row = json.loads(line)
                    if name == "exclusions" and row["post_id"] in released:
                        continue
                    pid = row.get("post_id") or row.get("source_post_id")
                    if name == "posts":
                        pid = row.get("id")
                    elif name == "tasks" and row["job_type"] == "status":
                        pid = row["payload"].get("id")
                    if pid in released and manifest.get("capturedAtNs", 0) <= released[pid]:
                        continue
                    yield row

        apply_exclusions(db, ((row["post_id"], row.get("fingerprints")) for row in records("exclusions")))
        for row in records("rules"):
            db.execute(
                "INSERT INTO users(user_id) VALUES (%s) ON CONFLICT DO NOTHING",
                (identifier(row["user_id"]),),
            )
            db.execute(
                "INSERT INTO media_rules VALUES (%s,%s) ON CONFLICT DO NOTHING",
                (row["user_id"], row["sha256"]),
            )
        count = 0
        for row in records("posts"):
            source = row.pop("_provider", "restore")
            endpoint = row.pop("_endpoint", None)
            check_endpoint(source, endpoint)
            if source != "restore" and source not in EVIDENCE_SOURCES:
                raise ValueError("Invalid provider in archive")
            if "_evidence" in row:
                from .evidence import sanitize

                row["_evidence"] = sanitize(row["_evidence"])
            # Older bundles may hold several complete versions of a repost.
            # Keep their media slots without expanding sparse event references.
            count += ingest_page(
                db, {"posts": [row]}, source, endpoint=endpoint, preserve_snapshots=True,
                restore_profiles_separately="authors" in files and manifest.get("authorHistory") is True,
            )["saved"]
        for row in records("versionTimes"):
            db.execute(
                "UPDATE post_versions SET observed_at=%s WHERE post_id=%s AND content_sha256=%s",
                (row["observed_at"], identifier(row["post_id"]), row["content_sha256"]),
            )
        for profile in records("authors"):
            run = db.execute("""INSERT INTO fetch_runs(source_name,source_version,purpose,state,finished_at)
                       VALUES ('restore','1','profile','finished',now()) RETURNING run_id""").fetchone()[
                "run_id"
            ]
            rid = db.execute(
                """INSERT INTO raw_responses(run_id,endpoint_name,body_sanitization_version,record_scoped,last_parse_state,last_parsed_at)
                       VALUES (%s,'profile','normalized-record-v1',true,'parsed',now()) RETURNING response_id""",
                (run,),
            ).fetchone()["response_id"]
            observed_at = timestamp(profile.get("observed_at"))
            for edit in profile.get("edits") or []:
                upsert_author(
                    db, clean_author({"id": profile["id"], "name": edit.get("name"), "bio": edit.get("bio")}),
                    rid, observed_at=observed_at, private=edit.get("private") is True,
                )
            upsert_author(
                db, clean_author(profile), rid,
                raw_profile=snapshot_profile(profile.get("raw_profile"), profile["id"]),
                private=profile.get("private_profile") is True, observed_at=observed_at,
            )
        for row in records("relations"):
            source, target = identifier(row["source_post_id"]), identifier(row["target_post_id"])
            if db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (source,)).fetchone():
                continue
            for pid in (source, target):
                db.execute("INSERT INTO posts(post_id) VALUES (%s) ON CONFLICT DO NOTHING", (pid,))
            db.execute(
                """INSERT INTO post_relations SELECT %s,%s,%s,response_id,now() FROM captured_items WHERE post_id IN (%s,%s)
                        ORDER BY response_id DESC LIMIT 1 ON CONFLICT DO NOTHING""",
                (source, target, row["relation_type"], source, target),
            )
            if row["relation_type"] == "reply_to" and row.get("spam_evidence") in ("item", "prompt"):
                db.execute(
                    """INSERT INTO reply_labels(post_id,parent_id,label,evidence)
                       SELECT source_post_id,target_post_id,'probable_spam',%s
                       FROM post_relations WHERE source_post_id=%s AND target_post_id=%s AND relation_type='reply_to'
                       ON CONFLICT DO NOTHING""",
                    (row["spam_evidence"], source, target),
                )
        if "privateLinks" in files:
            _restore_private_links(db, records("privateLinks"))
        else:
            _restore_private_links(db, _legacy_private_links(records("posts")))
        for row in records("marks"):
            db.execute(
                "UPDATE marks SET liked=%s,bookmarked=%s WHERE post_id=%s",
                (row["liked"], row["bookmarked"], row["post_id"]),
            )
        with tempfile.TemporaryDirectory(prefix="xarchive-restore-") as temp:
            from itertools import chain

            for row in chain(records("media"), records("profiles")):
                if (
                    "post_id" in row
                    and db.execute(
                        "SELECT 1 FROM exclusions WHERE post_id=%s", (row["post_id"],)
                    ).fetchone()
                ):
                    continue
                sha = row["sha"]
                if (
                    not isinstance(sha, str)
                    or not re.fullmatch("[0-9a-f]{64}", sha)
                    or sha not in manifest["objects"]
                ):
                    raise ValueError("Missing media manifest entry")
                dest = Path(temp) / sha
                if not dest.exists():
                    info = archive.getinfo("objects/" + sha)
                    if info.file_size != manifest["objects"][sha] or info.file_size > int(
                        os.getenv("ARCHIVE_MAX_MEDIA_BYTES", 512 * 1024 * 1024)
                    ):
                        raise ValueError("Invalid backup object size")
                    with archive.open(info) as src, dest.open("xb") as dst:
                        shutil.copyfileobj(src, dst, CHUNK)
                    with dest.open("rb") as src:
                        if hashlib.file_digest(src, "sha256").hexdigest() != sha:
                            raise ValueError("Invalid backup object checksum")
                if "user_id" in row:
                    v = db.execute(
                        "SELECT variant_id FROM profile_assets a JOIN media_variants USING(slot_id) WHERE user_id=%s AND role=%s AND a.source_url=%s",
                        (row["user_id"], row["role"], row["source_url"]),
                    ).fetchone()
                else:
                    v = db.execute(
                        """SELECT variant_id FROM post_versions JOIN media_slots ON post_version_id=version_id JOIN media_variants USING(slot_id)
                    WHERE post_id=%s AND content_sha256=%s AND slot_index=%s AND role=%s""",
                        (row["post_id"], row["content_sha256"], row["slot_index"], row.get("role", "attachment")),
                    ).fetchone()
                if not v:
                    raise ValueError("Unable to match restored media slot")
                publish_file(db, v["variant_id"], dest, restore_verified=True)
                db.execute(
                    "UPDATE jobs SET state='succeeded',lease_owner=NULL,lease_until=NULL WHERE media_variant_id=%s",
                    (v["variant_id"],),
                )
        for r in records("targets"):
            item = ("handle", r["handle"])
            policy = policies([item], [r.get("capture_policy", {})])[item]
            db.execute(
                """INSERT INTO targets(handle,source,state,next_sync,last_success,user_id,head_ids,capture_policy) VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(handle) DO NOTHING""",
                tuple(
                    r[k]
                    for k in (
                        "handle",
                        "source",
                        "state",
                        "next_sync",
                        "last_success",
                        "user_id",
                        "head_ids",
                    )
                ) + (Jsonb(policy),),
            )
        for r in records("remoteAccounts"):
            db.execute(
                """INSERT INTO remote_accounts(handle,user_id,reason,observed_at,resolved_at)
                   VALUES (%(handle)s,%(user_id)s,%(reason)s,%(observed_at)s,%(resolved_at)s)
                   ON CONFLICT DO NOTHING""", r,
            )
        for r in records("remotePosts"):
            db.execute(
                """INSERT INTO remote_posts(post_id,reason,observed_at,resolved_at)
                   SELECT post_id,%(reason)s,%(observed_at)s,%(resolved_at)s FROM posts
                   WHERE post_id=%(post_id)s AND NOT is_stub AND selected_version_id IS NOT NULL
                   AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=%(post_id)s)
                   ON CONFLICT DO NOTHING""", r,
            )
        for r in records("profilePins"):
            db.execute(
                """INSERT INTO profile_pins(user_id,post_id,observed_at)
                   SELECT user_id,%(post_id)s,%(observed_at)s FROM users WHERE user_id=%(user_id)s
                   AND NOT EXISTS (SELECT FROM exclusions WHERE post_id=%(post_id)s)
                   ON CONFLICT DO NOTHING""", r,
            )
        for r in records("progress"):
            check_endpoint(r.get("provider"), r.get("endpoint"))
            if r.get("reply_ids"):
                # The independent deletion journal may be newer than this snapshot.
                retained = {
                    row["post_id"]
                    for row in db.execute(
                        "SELECT post_id FROM posts WHERE post_id=ANY(%s) AND NOT is_stub",
                        (r["reply_ids"],),
                    )
                }
                if len(retained) != len(r["reply_ids"]) and r.get("reply_state") != "visible_only":
                    r["reply_state"] = "partial"
                r["reply_ids"] = sorted(retained)
                r["direct_reply_ids"] = sorted(retained.intersection(r.get("direct_reply_ids") or []))
            # Older bundles contain progress without the completed job.
            # A missing count or an exclusion is not a fresh comment request.
            if (
                r.get("provider") == "fxembed" and r.get("mode") == "status"
                and r["state"] == "endpoint_exhausted" and not r.get("cursor")
                and (r.get("reply_state") == "partial" or (
                    r.get("reply_state") == "status_only" and r.get("reported_replies") != 0
                ))
            ):
                r["reply_state"] = "visible_only"
            db.execute(
                """INSERT INTO source_progress(scope,cursor,seen,state,pages,updated_at,provider,target,mode,
                    requested_from,requested_until,observed_from,observed_until,
                    endpoint,reported_replies,reply_state,reply_ids,direct_reply_ids)
                    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                        ON CONFLICT(scope) DO NOTHING""",
                tuple(r[k] for k in ("scope", "cursor", "seen", "state", "pages", "updated_at"))
                + tuple(
                    r.get(k)
                    for k in (
                        "provider",
                        "target",
                        "mode",
                        "requested_from",
                        "requested_until",
                        "observed_from",
                        "observed_until",
                        "endpoint",
                        "reported_replies",
                        "reply_state",
                        "reply_ids",
                        "direct_reply_ids",
                    )
                ),
            )
        for r in records("parseFailures"):
            if (
                r["post_id"]
                and db.execute("SELECT 1 FROM exclusions WHERE post_id=%s", (r["post_id"],)).fetchone()
            ):
                continue
            db.execute(
                """INSERT INTO parse_failures VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING""",
                (
                    r["scope"],
                    r["provider"],
                    r["record_hash"],
                    r["post_id"],
                    Jsonb(r["body"]) if r["body"] is not None else None,
                    r["error_code"],
                    r["captured_at"],
                ),
            )
        for r in records("tasks"):
            if r["job_type"] not in ("timeline", "window", "status"):
                raise ValueError("Unexpected saved job type")
            if (
                r["job_type"] == "status"
                and db.execute(
                    "SELECT 1 FROM exclusions WHERE post_id=%s", (r["payload"].get("id"),)
                ).fetchone()
            ):
                continue
            db.execute(
                """INSERT INTO jobs(job_type,dedupe_key,payload,state,run_after,attempts,max_attempts,last_error_code)
                        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(job_type,dedupe_key) DO NOTHING""",
                (
                    r["job_type"],
                    r["dedupe_key"],
                    Jsonb(r["payload"]),
                    "ready" if r["state"] == "leased" else r["state"],
                    r["run_after"],
                    max(0, r["attempts"] - (r["state"] == "leased")),
                    r["max_attempts"],
                    r["last_error_code"],
                ),
            )
    retain_restored_decisions(db, latest_journal)
    return {"recordSnapshots": count}

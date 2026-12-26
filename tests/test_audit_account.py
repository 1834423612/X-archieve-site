import json
import subprocess
import sys
import unittest

from worker.database import connect
from worker.ingest import ingest_page, queue

OWNER = {"id": "998811", "handle": "audit_owner"}
OTHER = {"id": "998812", "handle": "audit_other"}
IMAGE = {"kind": "image", "url": "https://pbs.twimg.com/media/test.jpg"}


def attach(db, post, checksum, replicas):
    db.execute(
        "INSERT INTO objects(sha256,size_bytes) VALUES (%s,123) ON CONFLICT DO NOTHING",
        (checksum,),
    )
    db.execute(
        """UPDATE media_variants SET state='verified', verified_at=now(), object_sha256=%s
           FROM media_slots s JOIN posts p ON p.selected_version_id=s.post_version_id
           WHERE p.post_id=%s AND s.slot_id=media_variants.slot_id""",
        (checksum, post),
    )
    for backend, retired in replicas:
        db.execute(
            """INSERT INTO object_replicas(object_sha256,backend,storage_name,location_key,state,
                    verification_method,stored_at,verified_at,retired)
               VALUES (%s,%s,%s,%s,'verified','sha256_readback',now(),now(),%s)""",
            (checksum, backend, backend, checksum, retired),
        )


class AccountAuditTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)

    def report(self):
        from worker.audit_account import audit_account

        return audit_account(self.db, "@AUDIT_owner")

    def test_cli_returns_unknown_not_an_empty_archive_for_unresolved_handles(self):
        proc = subprocess.run(
            [sys.executable, "-m", "worker.audit_account", "@never_seen_13"],
            text=True,
            check=False,
            capture_output=True,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["accounts"][0]["handle"], "never_seen_13")
        self.assertIsNone(data["accounts"][0]["timeline"])
        self.assertIsNone(data["accounts"][0]["media"])
        self.assertGreaterEqual(data["elapsedMs"], 0)

    def test_timeline_distinguishes_events_from_displayed_posts_and_reports_failures(
        self,
    ):
        db = self.db
        ingest_page(
            db,
            {
                "posts": [
                    {
                        "id": "998801",
                        "author": OWNER,
                        "text": "internal",
                        "createdAt": "2025-12-20T03:00:00Z",
                    },
                    {
                        "id": "998802",
                        "author": OWNER,
                        "kind": "reply",
                        "replyTo": "998803",
                    },
                    {"id": "998803", "author": OTHER, "text": "elsewhere"},
                    {
                        "id": "998803",
                        "author": OTHER,
                        "owner": OWNER,
                        "kind": "repost",
                        "eventId": "998804",
                    },
                    {
                        "id": "998803",
                        "author": OTHER,
                        "owner": OWNER,
                        "kind": "repost",
                        "eventId": "998805",
                    },
                ]
            },
        )
        db.execute(
            "INSERT INTO targets(handle,user_id,source,state,last_success) VALUES ('audit_owner','998811','fxembed','waiting',now())"
        )
        queue(
            db,
            "timeline",
            "audit1",
            {"handle": "audit_owner", "source": "fxembed", "scope": "audit1"},
        )
        queue(db, "timeline", "audit2", {"handle": "audit_other", "source": "fxembed"})
        db.execute(
            "UPDATE jobs SET state='paused',last_error_code='http_429',last_error_message='private' WHERE dedupe_key IN ('audit1','audit2')"
        )
        db.execute("""INSERT INTO source_progress(scope,target,mode,pages,state,cursor)
                      VALUES ('audit1:fxembed','audit_owner','timeline',3,'in_progress','private')""")
        report = self.report()
        events = report["timeline"]
        self.assertEqual(
            (events["original"], events["reply"], events["repost"]), (1, 1, 2)
        )
        self.assertEqual(events["displayedPosts"], 3)
        self.assertEqual(events["unknownDates"], 3)
        self.assertIsNone(report["reportedPostCount"])
        self.assertEqual(report["sources"]["timeline"]["paused"], 1)
        self.assertEqual(report["sourceErrors"], {"http_429": 1})
        self.assertEqual(report["latestTimeline"]["pages"], 3)
        self.assertTrue(report["latestTimeline"]["hasCursor"])
        self.assertTrue(report["target"]["lastSuccess"])
        self.assertNotIn("internal", json.dumps(report, default=str))
        self.assertNotIn("private", json.dumps(report, default=str))

    def test_counts_verified_slots_only_with_live_replicas_and_deduplicates_bytes(self):
        db = self.db
        ingest_page(
            db,
            {
                "posts": [
                    {
                        "id": "998811",
                        "author": OWNER,
                        "text": "before",
                        "media": [IMAGE],
                    }
                ]
            },
        )
        ingest_page(
            db,
            {
                "posts": [
                    {
                        "id": "998811",
                        "author": dict(OWNER, avatar=IMAGE["url"]),
                        "text": "after",
                        "media": [IMAGE],
                    },
                    {"id": "998812", "author": OWNER, "media": [IMAGE]},
                    {"id": "998813", "author": OWNER, "media": [IMAGE]},
                    {"id": "998814", "author": OWNER, "media": [IMAGE]},
                    {"id": "998815", "author": OWNER, "media": [{"kind": "video"}]},
                    {"id": "998816", "author": OWNER, "media": [IMAGE]},
                    {"id": "998817", "author": OTHER, "media": [IMAGE]},
                ]
            },
        )
        attach(db, "998811", "a" * 64, [("r2", False), ("local", False)])
        attach(db, "998812", "a" * 64, [])
        attach(db, "998813", "b" * 64, [("r2", False)])
        attach(db, "998814", "c" * 64, [("r2", True)])
        attach(db, "998816", "d" * 64, [("local", False)])
        db.execute(
            "UPDATE jobs SET state='dead_letter',last_error_code='http_403' WHERE payload->>'profile'='998811'"
        )
        result = self.report()
        current = result["media"]["current"]
        self.assertEqual(current["slots"], 6)
        self.assertEqual(current["verified"], 4)
        self.assertEqual(current["local"], 3)
        self.assertEqual(current["r2"], 3)
        self.assertEqual(current["r2Only"], 1)
        self.assertEqual(current["missing"], {"unavailable": 1, "no_live_replica": 1})
        self.assertEqual(current["kinds"], {"image": 5, "video": 1})
        self.assertEqual(result["media"]["history"]["slots"], 1)
        self.assertEqual(result["media"]["profile"]["slots"], 1)
        self.assertEqual(result["storage"]["uniqueObjects"], 3)
        self.assertEqual(result["storage"]["uniqueBytes"], 369)
        self.assertEqual(result["storage"]["r2Bytes"], 246)
        self.assertEqual(result["storage"]["localBytes"], 246)
        self.assertEqual(result["downloadErrors"], {"http_403": 1})
        self.assertEqual(result["downloads"]["dead_letter"], 1)

    def test_account_id_pinning_does_not_mix_reassigned_handle_tasks(self):
        db = self.db
        ingest_page(
            db,
            {
                "posts": [
                    {"id": "991001", "author": OWNER},
                    {"id": "991002", "author": dict(OTHER, handle="audit_owner")},
                ]
            },
        )
        self.assertIsNone(self.report()["id"])
        db.execute(
            "INSERT INTO targets(handle,user_id,source) VALUES ('audit_owner','998811','fxembed')"
        )
        queue(
            db,
            "timeline",
            "former",
            {"handle": "audit_owner", "userId": "998812", "source": "fxembed"},
        )
        queue(
            db,
            "timeline",
            "current",
            {"handle": "audit_owner", "userId": "998811", "source": "fxembed"},
        )
        db.execute(
            "UPDATE user_snapshots SET source_post_count=31 WHERE user_id='998811'"
        )
        result = self.report()
        self.assertEqual(result["timeline"]["original"], 1)
        self.assertEqual(result["reportedPostCount"], 31)
        self.assertEqual(result["sources"]["timeline"], {"ready": 1})

    def test_slot_requires_all_promised_variants_and_reports_completion_latency(self):
        db = self.db
        ingest_page(
            db, {"posts": [{"id": "991011", "author": OWNER, "media": [IMAGE]}]}
        )
        attach(db, "991011", "b" * 64, [("r2", False)])
        db.execute("""INSERT INTO media_variants(slot_id,variant_key,response_id,source_url_observed_at,state)
                      SELECT slot_id,'original',response_id,now(),'queued' FROM media_variants
                      WHERE object_sha256=repeat('b',64)""")
        db.execute("""UPDATE jobs SET state='succeeded',created_at=now()-interval '10 seconds',updated_at=now()
                      WHERE job_type='download' AND payload->>'post'='991011'""")
        report = self.report()
        self.assertEqual(report["media"]["current"]["verified"], 0)
        self.assertEqual(report["media"]["current"]["missing"], {"queued": 1})
        self.assertEqual(report["storage"]["r2Bytes"], 123)
        self.assertEqual(report["downloadLatency"]["p50Seconds"], 10)
        self.assertEqual(report["downloadLatency"]["p95Seconds"], 10)

"""Regression tests for physical object lifetime using a private mock bucket."""

import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from PIL import Image
from test_r2 import MockBucket

from worker import jobs, media
from worker.database import connect
from worker.ingest import exclude, ingest_page


class ReplicaGC(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        # Other worker tests may have committed a maintenance tick.
        self.db.execute("UPDATE object_gc_schedule SET next_scan=now()")
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "ARCHIVE_STORAGE": "r2",
                    "R2_BUCKET": "fixture",
                    "ARCHIVE_INTENT_DIR": str(self.tmp / "intents"),
                },
            )
        )
        self.bucket = MockBucket()
        self.enterContext(patch.object(media, "bucket_client", return_value=self.bucket))
        self.a = self.tmp / "a.png"
        self.b = self.tmp / "b.png"
        Image.new("RGB", (3, 4), "blue").save(self.a)
        Image.new("RGB", (3, 4), "red").save(self.b)
        ingest_page(
            self.db,
            {
                "posts": [
                    {"id": str(pid), "author": {"id": "50"}, "media": [{"kind": "image"}]}
                    for pid in (71, 72)
                ]
            },
        )
        self.first, self.second = [
            v["variant_id"]
            for v in self.db.execute("SELECT variant_id FROM media_variants ORDER BY variant_id")
        ]
        self.rid = media.publish_file(self.db, self.first, self.a)

    def replica(self):
        return self.db.execute(
            "SELECT * FROM object_replicas WHERE replica_id=%s", (self.rid,)
        ).fetchone()

    def task(self):
        return self.db.execute(
            "SELECT * FROM jobs WHERE job_type='gc' AND dedupe_key=%s", (str(self.rid),)
        ).fetchone()

    def test_concurrent_duplicate_is_counted_until_one_physical_delete(self):
        sha = hashlib.sha256(self.b.read_bytes()).hexdigest()
        for_copy = (sha, self.b.stat().st_size, "image/png")
        winner, _ = media.plan_upload(self.db, self.first, *for_copy)
        loser, _ = media.plan_upload(self.db, self.second, *for_copy)
        for row in (winner, loser):
            media.record_intent(self.db, row)
            media.put(row, self.b, "image/png")
        media.finish_upload(self.db, self.first, winner)
        self.assertEqual(media.finish_upload(self.db, self.second, loser), winner["replica_id"])
        row = self.db.execute(
            "SELECT state,retired FROM object_replicas WHERE replica_id=%s", (loser["replica_id"],)
        ).fetchone()
        self.assertEqual(row, {"state": "verified", "retired": True})
        with patch.object(self.bucket, "delete_object", wraps=self.bucket.delete_object) as delete:
            media.collect_replica(self.db, loser["replica_id"])
            media.reap_uploads(self.db)
            delete.assert_called_once_with(Bucket="fixture", Key=loser["location_key"])
        self.assertEqual(media.record_bytes(self.db, self.first), self.b.read_bytes())
        self.assertEqual(media.record_bytes(self.db, self.second), self.b.read_bytes())

    def test_rebinding_only_reclaims_after_last_link_moves(self):
        media.publish_file(self.db, self.second, self.a)
        media.publish_file(self.db, self.first, self.b)
        self.assertIsNone(self.task())
        self.assertEqual(media.record_bytes(self.db, self.second), self.a.read_bytes())
        media.publish_file(self.db, self.second, self.b)
        self.assertTrue(self.replica()["retired"])
        self.assertEqual(self.task()["state"], "ready")
        media.collect_replica(self.db, self.rid)
        self.assertEqual(list(self.bucket.objects.values()), [self.b.read_bytes()])
        self.assertEqual(media.record_bytes(self.db, self.first), self.b.read_bytes())

    def test_rule_rejection_detaches_previous_digest(self):
        sha = hashlib.sha256(self.b.read_bytes()).hexdigest()
        self.db.execute("INSERT INTO media_rules VALUES ('50',%s)", (sha,))
        media.publish_file(self.db, self.first, self.b)
        variant = media.variant_info(self.db, self.first)
        self.assertEqual(variant["state"], "not_selected")
        self.assertIsNone(variant["object_sha256"])
        self.assertIsNone(variant["verified_at"])
        self.assertTrue(self.replica()["retired"])

    def test_periodic_sweep_requeues_missing_and_exhausted_jobs(self):
        self.db.execute(
            "UPDATE media_variants SET object_sha256=NULL,state='queued',verified_at=NULL WHERE variant_id=%s",
            (self.first,),
        )
        media.reap_uploads(self.db)
        self.assertTrue(self.replica()["retired"])
        old = self.task()
        self.db.execute(
            "UPDATE jobs SET state='dead_letter',attempts=max_attempts,run_after=now()-interval '2 hours' WHERE job_type='gc'"
        )
        media.reap_uploads(self.db)
        self.assertEqual(self.task()["state"], "dead_letter")
        self.db.execute("UPDATE object_gc_schedule SET next_scan=now()")
        media.reap_uploads(self.db)
        self.assertEqual(self.task()["state"], "ready")
        self.assertEqual(self.task()["job_id"], old["job_id"])
        self.assertEqual(self.task()["attempts"], 0)
        self.db.execute("DELETE FROM jobs WHERE job_type='gc'")
        self.db.execute("UPDATE object_gc_schedule SET next_scan=now()")
        media.reap_uploads(self.db)
        self.assertEqual(self.task()["state"], "ready")
        task = jobs.claim(self.db, lane="source")
        self.assertEqual(task["job_type"], "gc")
        jobs.process(self.db, task)
        self.assertFalse(self.bucket.objects)
        self.assertIsNone(self.replica())
        self.assertEqual(self.task()["state"], "succeeded")

    def test_non_media_object_references_are_not_garbage(self):
        sha = self.replica()["object_sha256"]
        self.db.execute(
            "INSERT INTO jobs(job_type,dedupe_key,object_sha256) VALUES ('hold','hold',%s)", (sha,)
        )
        exclude(self.db, "71")
        media.reap_uploads(self.db)
        self.assertIsNone(self.task())
        self.assertFalse(self.replica()["retired"])
        self.db.execute("UPDATE raw_responses SET body_object_sha256=%s", (sha,))
        self.db.execute("DELETE FROM jobs WHERE job_type='hold'")
        self.db.execute("UPDATE object_gc_schedule SET next_scan=now()")
        media.reap_uploads(self.db)
        self.assertIsNone(self.task())
        self.assertTrue(self.bucket.objects)

    def test_stale_retired_flag_cannot_delete_last_referenced_copy(self):
        self.db.execute("UPDATE object_replicas SET retired=true")
        with self.assertRaises(ValueError):
            media.collect_replica(self.db, self.rid)
        self.assertTrue(self.bucket.objects)
        self.assertIsNotNone(self.replica())

    def test_foreign_or_invalid_generation_cannot_be_deleted(self):
        original = self.replica()
        exclude(self.db, "71")
        for backend, bucket, key in [
            ("r2", "other", original["location_key"]),
            ("r2", "fixture", "objects/" + ("00/" + "0" * 64 + "/" + "1" * 32)),
            ("r2", "fixture", "other/file"),
            ("webdav", "local", original["location_key"]),
        ]:
            self.db.execute(
                "UPDATE object_replicas SET backend=%s,storage_name=%s,location_key=%s",
                (backend, bucket, key),
            )
            with self.subTest(backend=backend, bucket=bucket), self.assertRaises(ValueError):
                media.collect_replica(self.db, self.rid)
            self.assertIsNotNone(self.replica())
        self.assertTrue(self.bucket.objects)

    def test_broken_intent_or_delete_failure_cannot_stop_maintenance(self):
        root = media.intent_dir(self.db)
        (root / ("b" * 32)).write_text("invalid")
        key = "objects/cc/" + "c" * 64 + "/" + "d" * 32
        marker = root / ("d" * 32)
        marker.write_text(
            json.dumps({"backend": "r2", "storage_name": "fixture", "location_key": key})
        )
        with patch.object(self.bucket, "delete_object", side_effect=OSError("offline")) as delete:
            media.reap_uploads(self.db)
            media.reap_uploads(self.db)
            self.assertEqual(delete.call_count, 1)
        self.assertTrue(marker.exists())
        self.assertEqual(media.record_bytes(self.db, self.first), self.a.read_bytes())

    def test_rolled_back_put_is_rechecked_once_for_late_arrival(self):
        key = "objects/cc/" + "c" * 64 + "/" + "d" * 32
        marker = media.intent_dir(self.db) / ("d" * 32)
        marker.write_text(
            json.dumps({"backend": "r2", "storage_name": "fixture", "location_key": key})
        )
        self.bucket.objects["fixture", key] = b"rolled back"
        with patch.object(self.bucket, "delete_object", wraps=self.bucket.delete_object) as delete:
            media.reap_uploads(self.db)
            self.assertNotIn(("fixture", key), self.bucket.objects)
            self.bucket.objects["fixture", key] = b"late write"
            media.reap_uploads(self.db)
            self.assertEqual(delete.call_count, 1)
            delayed = marker.with_suffix(".recheck")
            os.utime(delayed, (1, 1))
            media.reap_uploads(self.db)
            media.reap_uploads(self.db)
            self.assertEqual(delete.call_count, 2)
        self.assertFalse(delayed.exists())
        self.assertNotIn(("fixture", key), self.bucket.objects)

    def test_sweep_skips_active_intents_in_one_pending_snapshot(self):
        row, _ = media.plan_upload(self.db, self.second, "c"*64, 123, "image/png")
        path = media.record_intent(self.db, row)
        with connect() as uploader:
            uploader.execute("SELECT pg_advisory_xact_lock(735399402,hashtext(%s))", (row["location_key"],))
            with patch.object(media, "_reap_intent", wraps=media._reap_intent) as reap:
                media.reap_uploads(self.db)
                self.assertTrue(path.exists())
                self.assertNotIn(path, [call.args[1] for call in reap.call_args_list])
        media.reap_uploads(self.db)
        self.assertTrue(self.db.execute("SELECT retired FROM object_replicas WHERE replica_id=%s",
                                      (row["replica_id"],)).fetchone()["retired"])

    def test_pending_repair_only_handles_own_bucket_and_valid_keys(self):
        row, _ = media.plan_upload(self.db, self.second, "b" * 64, 123, "image/png")

        def retired():
            return self.db.execute(
                "SELECT retired FROM object_replicas WHERE replica_id=%s", (row["replica_id"],)
            ).fetchone()["retired"]

        with patch.dict(os.environ, {"R2_BUCKET": "other"}):
            media.reap_uploads(self.db)
        self.assertFalse(retired())
        self.db.execute("UPDATE object_replicas SET location_key='misc' WHERE state='pending'")
        media.reap_uploads(self.db)
        self.assertFalse(retired())
        self.db.execute(
            "UPDATE object_replicas SET location_key=%s WHERE state='pending'",
            (row["location_key"],),
        )
        media.reap_uploads(self.db)
        self.assertTrue(retired())
        self.assertEqual(media.record_bytes(self.db, self.first), self.a.read_bytes())

    def test_repair_respects_manually_paused_collection(self):
        exclude(self.db, "71")
        self.db.execute(
            "UPDATE jobs SET state='paused',last_error_code='manual_pause' WHERE job_type='gc'"
        )
        media.reap_uploads(self.db)
        self.assertEqual(self.task()["state"], "paused")
        self.assertTrue(self.bucket.objects)

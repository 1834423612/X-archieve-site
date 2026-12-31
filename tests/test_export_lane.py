"""Reading ZIPs must be claimable independently of provider and media workers."""

import tempfile
import threading
import unittest
from contextlib import contextmanager, nullcontext
from unittest.mock import patch
from uuid import uuid4

from worker import export_jobs, jobs
from worker.api import app
from worker.database import connect
from worker.ingest import LOCK, guard, queue


class ExportLaneTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def enqueue(self, kind):
        key = str(uuid4())
        payload = {"source": "fxembed"} if kind == "timeline" else {}
        if kind == "reading_export":
            payload = {"exportId": key}
        queue(self.db, kind, key, payload)

    def test_one_export_worker_with_or_without_separate_media_workers(self):
        for configured, downloads in [(0, 0), (2, 2), (20, 4)]:
            with patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": str(configured)}):
                lanes = jobs.queue_lanes()
            self.assertEqual(lanes.count("export"), 1)
            self.assertEqual(lanes.count("download"), downloads)
            self.assertEqual(len(lanes), downloads + 2)
            self.assertNotIn("all", lanes)

    def test_export_exclusivity_and_provider_cooldown(self):
        for kind in ("reading_export", "timeline", "gc", "download"):
            self.enqueue(kind)
        self.db.execute("UPDATE jobs SET priority=1 WHERE job_type='download'")
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.assertEqual(jobs.claim(self.db, lane="export")["job_type"], "reading_export")
        self.assertIsNone(jobs.claim(self.db, lane="export"))
        self.assertEqual(jobs.claim(self.db, lane="download")["job_type"], "download")
        self.assertEqual(jobs.claim(self.db, lane="source")["job_type"], "gc")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.db.execute("DELETE FROM provider_cooldowns")
        self.assertEqual(jobs.claim(self.db, lane="source")["job_type"], "timeline")

    def test_non_export_lanes_never_take_ready_or_expired_export_leases(self):
        self.enqueue("reading_export")
        with patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": "0"}):
            combined = jobs.queue_lanes()[0]
        for lane in ("source", "download", combined):
            self.assertIsNone(jobs.claim(self.db, lane=lane))
        first = jobs.claim(self.db, lane="export")
        self.db.execute("UPDATE jobs SET lease_until=now()-interval '1 minute'")
        self.assertIsNone(jobs.claim(self.db, lane=combined))
        second = jobs.claim(self.db, lane="export")
        self.assertEqual(first["job_id"], second["job_id"])
        self.assertGreater(second["lease_token"], first["lease_token"])
        with self.assertRaises(jobs.LostLease):
            jobs.fence(self.db, first)

    def test_zero_media_combined_worker_keeps_downloads_and_source_jobs(self):
        with patch.dict("os.environ", {"ARCHIVE_MEDIA_WORKERS": "0"}):
            combined = jobs.queue_lanes()[0]
        for kind in ("reading_export", "timeline", "download"):
            self.enqueue(kind)
        self.assertEqual(jobs.claim(self.db, lane=combined)["job_type"], "download")
        self.assertEqual(jobs.claim(self.db, lane=combined)["job_type"], "timeline")
        self.assertIsNone(jobs.claim(self.db, lane=combined))
        # An explicit, one-shot claim still covers every job type.
        self.assertEqual(jobs.claim(self.db)["job_type"], "reading_export")

    def test_guarded_maintenance_does_not_delay_an_export_claim(self):
        self.enqueue("reading_export")
        self.db.execute("SET LOCAL lock_timeout='400ms'")
        with (
            connect() as writer,
            patch("worker.jobs.connect", return_value=nullcontext(self.db)),
            patch("worker.jobs.process") as run,
        ):
            guard(writer)
            self.assertTrue(jobs.tick(lane="export"))
            self.assertFalse(jobs.tick(lane="export"))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[1]["job_type"], "reading_export")

    def test_zip_generation_does_not_hold_the_archive_writer_lock(self):
        self.enqueue("reading_export")
        job = jobs.claim(self.db, lane="export")
        self.db.execute("INSERT INTO users(user_id) VALUES ('999')")
        self.db.execute(
            "INSERT INTO reading_exports(export_id,account_id,job_id) VALUES (%s,'999',%s)",
            (job["payload"]["exportId"], job["job_id"]),
        )

        def build(db, destination, account, **kwargs):
            with connect() as writer:
                self.assertTrue(
                    writer.execute(
                        "SELECT pg_try_advisory_xact_lock(%s) available", (LOCK,)
                    ).fetchone()["available"]
                )
            destination.write_bytes(b"test")
            return {"events": 0, "missingAttachments": 0}

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}),
            patch("worker.export_jobs.export_reader", side_effect=build),
        ):
            jobs.process(self.db, job)
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE job_id=%s", (job["job_id"],)).fetchone()[
                "state"
            ],
            "succeeded",
        )

    def test_cloud_interruption_cannot_repeat_a_committed_reservation(self):
        self.run_cloud_job("interrupt")

    def test_cloud_success_publishes_membership_after_the_reservation_commit(self):
        self.run_cloud_job("success")

    def test_cloud_exclusion_after_last_probe_revokes_package_on_publication(self):
        self.run_cloud_job("excluded")

    def run_cloud_job(self, outcome):
        import zipfile

        from test_edge_media import CONFIG

        from worker import export_budget

        # Use the actual queue and lease. Keep the committed test ledger and
        # export metadata private to this connection.
        for table in ("reading_exports", "reading_export_usage", "reading_export_posts", "reading_export_deletions"):
            self.db.execute(f"CREATE TEMP TABLE {table} (LIKE xarchive.{table} INCLUDING ALL)")
        self.enqueue("reading_export")
        job = jobs.claim(self.db, lane="export")
        eid = job["payload"]["exportId"]
        self.db.execute("INSERT INTO reading_exports(export_id,account_id,job_id) VALUES (%s,'999',%s)",
                        (eid, job["job_id"]))

        def remove_job():
            self.db.rollback()
            self.db.execute("DELETE FROM jobs WHERE job_id=%s AND dedupe_key=%s",(job["job_id"],eid))
            self.db.commit()

        self.addCleanup(remove_job)
        self.db.commit()

        def build(db,destination,account,*,record_member,media_plan):
            record_member("37")
            with zipfile.ZipFile(destination,"w") as z:
                z.writestr("test","test")
            sha="9"*64
            media_plan[f"objects/{sha}.jpg"] = {
                "backend":"r2","storage_name":CONFIG["R2_BUCKET"],"object_sha256":sha,
                "location_key":f"objects/99/{sha}/" + uuid4().hex,"size_bytes":65536,
                "provider_etag":None,
            }
            return {"events":1,"missingAttachments":0}

        def send(*args):
            self.assertEqual(self.db.info.transaction_status.name,"IDLE")
            args[-1]()  # a periodic lease validation must also end its transaction
            self.assertEqual(self.db.info.transaction_status.name,"IDLE")
            with connect() as observer:
                row=observer.execute("SELECT payload ? 'exportReserved' mark FROM jobs WHERE job_id=%s",
                                     (job["job_id"],)).fetchone()
                self.assertTrue(row["mark"])
                self.assertTrue(observer.execute(
                    "SELECT pg_try_advisory_xact_lock(hashtextextended('reading-file:'||%s,0)) free", (eid,)
                ).fetchone()["free"])
            if outcome == "interrupt":
                raise jobs.LostLease()
            if outcome == "excluded":
                self.db.execute("INSERT INTO reading_export_deletions VALUES ('37',nextval('reading_export_epoch'))")
                self.db.commit()
            return args[5], args[6], 66000

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict("os.environ",{**CONFIG,"ARCHIVE_EXPORT_DIR":tmp,"ARCHIVE_EXPORT_MODE":"worker"}),
            patch("worker.export_jobs.export_reader",side_effect=build) as write,
            patch("worker.export_pack.bucket_client"),
            patch("worker.export_pack.edge_media.Client"),
            patch("worker.export_pack._send", side_effect=send) as transfer,
        ):
            if outcome != "interrupt":
                jobs.process(self.db, job)
                self.db.commit()
                row = self.db.execute(
                    """SELECT j.state,e.events,e.r2_bucket,e.size_bytes,e.expires_at>now() valid,
                              e.revoked_at IS NOT NULL revoked, p.post_id, j.payload ? 'exportReserved' reserved
                         FROM reading_exports e JOIN jobs j USING(job_id) JOIN reading_export_posts p USING(export_id)
                        WHERE e.export_id=%s""", (eid,)
                ).fetchone()
                self.assertEqual(row, {"state": "succeeded", "events": 1, "r2_bucket": CONFIG["R2_BUCKET"],
                                       "size_bytes": 66000, "valid": True, "revoked": outcome == "excluded",
                                       "post_id": "37", "reserved": True})
                self.assertEqual(export_budget.report(self.db)["dayCalls"]["used"], 1)
                self.assertFalse(export_jobs.directory(eid).exists())
                self.assertIsNone(self.db.execute("SELECT to_regclass('pg_temp.reading_members') tmp").fetchone()["tmp"])
                transfer.assert_called_once()
                write.assert_called_once()
                return
            with self.assertRaises(jobs.LostLease):
                jobs.process(self.db,job)
            self.db.rollback()
            self.db.execute("UPDATE jobs SET lease_until=clock_timestamp()-interval '1 minute' WHERE job_id=%s",(job["job_id"],))
            retry=jobs.claim(self.db,lane="export")
            self.assertEqual(retry["job_id"],job["job_id"])
            with self.assertRaisesRegex(export_budget.PackError,"export_interrupted") as failure:
                jobs.process(self.db,retry)
            jobs.handle_failure(self.db,retry,failure.exception)
            self.assertEqual(self.db.execute("SELECT state FROM jobs WHERE job_id=%s",(job['job_id'],)).fetchone()["state"],"paused")
            self.assertEqual(export_budget.report(self.db)["dayCalls"]["used"],1)
            self.assertFalse(export_jobs.prepare_export_retry(self.db, job["job_id"], confirmed=True))
            transfer.assert_called_once()
            write.assert_called_once()

    def test_new_zip_wakes_export_lane_only_after_transaction_commit(self):
        wake = threading.Event()
        self.db.execute("INSERT INTO users(user_id) VALUES ('999')")

        @contextmanager
        def submission():
            yield self.db
            self.assertFalse(wake.is_set(), "A worker could poll before the job is visible")

        stopped = threading.Event()
        polls = []

        def poll(**kwargs):
            polls.append(kwargs["lane"])
            if len(polls) == 2:
                stopped.set()
                return True
            return False

        with (
            patch.object(export_jobs, "_requested", wake, create=True),
            patch("worker.export_access.resolve", return_value={"999": None}),
            patch("worker.export_jobs.connect", side_effect=submission),
            patch("worker.jobs.tick", side_effect=poll),
            patch.object(stopped, "wait", side_effect=AssertionError("Slept through a queued export")),
        ):
            response = app.test_client().post("/api/accounts/999/exports", json={"confirm": True})
            self.assertEqual(response.status_code, 202)
            self.assertTrue(wake.is_set())
            jobs.run_queue("export", stopped)
        self.assertEqual(polls, ["export", "export"])
        self.assertFalse(wake.is_set())

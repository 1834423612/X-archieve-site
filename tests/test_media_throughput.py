"""Isolated media queue regressions. No real CDN or object store requests."""

import hashlib
import io
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

from PIL import Image

from worker import jobs, media
from worker.database import connect
from worker.ingest import ingest_page


class QueueMaintenance(TestCase):
    def test_periodic_sweep_is_shared_without_delaying_scheduling_or_claims(self):
        with (
            connect() as db,
            patch.object(jobs, "connect", return_value=nullcontext(db)),
            patch.object(jobs, "_next_maintenance", 0, create=True),
            patch("worker.jobs.monotonic", create=True) as clock,
            patch.object(jobs, "schedule", wraps=jobs.schedule) as schedule,
            patch.object(jobs, "reap_uploads", wraps=jobs.reap_uploads) as uploads,
            patch.object(jobs, "reap_exports", wraps=jobs.reap_exports) as exports,
            patch.object(jobs, "claim", wraps=jobs.claim) as claim,
        ):
            clock.return_value = 100
            self.assertFalse(jobs.tick(lane="source"))
            self.assertFalse(jobs.tick(lane="source"))
            clock.return_value = 109
            self.assertFalse(jobs.tick(lane="archive"))
            clock.return_value = 110
            self.assertFalse(jobs.tick(lane="source"))
            self.assertEqual(schedule.call_count, 4)
            self.assertEqual(claim.call_count, 4)
            self.assertEqual(uploads.call_count, 2)
            self.assertEqual(exports.call_count, 2)
            self.assertFalse(jobs.tick(lane="all"))
            self.assertEqual(uploads.call_count, 3)
            self.assertEqual(exports.call_count, 3)
            db.rollback()

    def test_only_one_lane_wins_each_sweep_interval(self):
        with (
            patch.object(jobs, "_next_maintenance", 0, create=True),
            patch("worker.jobs.monotonic", create=True) as clock,
            ThreadPoolExecutor(max_workers=4) as pool,
        ):
            for now in (100, 110, 121):
                clock.return_value = now
                self.assertEqual(sum(pool.map(lambda _: jobs._maintenance_due(), range(12))), 1)


class DownloadPublication(TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {
            "ARCHIVE_STORAGE": "local", "ARCHIVE_MEDIA_ROOT": tmp + "/media",
            "ARCHIVE_INTENT_DIR": tmp + "/intents",
        }))
        self.enterContext(patch.object(jobs, "ROOT", Path(tmp)))
        self.enterContext(patch.object(
            jobs, "download", side_effect=lambda url, path: Image.new("RGB", (4, 3)).save(path, "PNG")
        ))
        self.conn = self.enterContext(connect())
        self.addCleanup(self.conn.rollback)
        self.db = MagicMock(wraps=self.conn)
        self.db.rollback.side_effect = lambda: None
        self.db.commit.side_effect = self.observe
        self.snapshots = []
        self.intents = media.intent_dir(self.conn)
        ingest_page(self.conn, {"posts": [
            {"id": pid, "author": {"id": "6190"},
             "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/" + pid + ".png"}]}
            for pid in ("6191", "6192")
        ]})
        self.job = jobs.claim(self.conn, lane="download")

    def observe(self):
        self.snapshots.append(self.conn.execute(
            """SELECT j.state AS job,v.state AS media FROM jobs j
               JOIN media_variants v ON v.variant_id=j.media_variant_id WHERE j.job_id=%s""",
            (self.job["job_id"],),
        ).fetchone())

    def test_fresh_and_reused_bytes_settle_together_with_the_lease(self):
        for _ in range(2):
            jobs.process(self.db, self.job)
            self.observe()
            self.assertEqual(self.snapshots[-1], {"job": "succeeded", "media": "verified"})
            self.assertNotIn({"job": "leased", "media": "verified"}, self.snapshots)
            self.assertEqual(list(self.intents.glob("*")), [])
            self.job = jobs.claim(self.conn, lane="download")
        self.assertEqual(self.conn.execute("SELECT count(*) AS n FROM object_replicas").fetchone()["n"], 1)

    def test_failed_final_commit_leaves_durable_recovery_marker(self):
        def fail_after_readback():
            self.observe()
            if self.snapshots[-1]["media"] == "verified":
                raise OSError("Lost commit acknowledgement")

        self.db.commit.side_effect = fail_after_readback
        with self.assertRaisesRegex(OSError, "Lost commit"):
            jobs.process(self.db, self.job)
        self.assertEqual(len(list(self.intents.glob("*"))), 1)

    def test_lost_lease_after_transfer_does_not_publish_or_release(self):
        put = media.put

        def supersede(*args):
            put(*args)
            self.conn.execute("UPDATE jobs SET lease_token=lease_token+1 WHERE job_id=%s", (self.job["job_id"],))

        with patch.object(media, "put", side_effect=supersede), self.assertRaises(jobs.LostLease):
            jobs.process(self.db, self.job)
        self.observe()
        self.assertEqual(self.snapshots[-1], {"job": "leased", "media": "queued"})
        self.assertEqual(len(list(self.intents.glob("*"))), 1)


class QueueConnections(TestCase):
    def test_download_lane_reuses_only_a_revalidated_public_origin(self):
        pool = MagicMock()
        response = pool.urlopen.return_value.__enter__.return_value
        response.status = 200
        response.stream.return_value = [b"image"]
        url = "https://pbs.twimg.com/media/one.jpg"
        addresses = ["8.8.8.8", "8.8.8.8", "8.8.4.4", "127.0.0.1"]

        def read(*_):
            for _ in range(3):
                with media.media_response(url) as (_, parts):
                    self.assertEqual(b"".join(parts), b"image")
            with self.assertRaises(ValueError), media.media_response(url):
                self.fail("Private address reached transport")

        with (
            patch("worker.jobs._run_queue", side_effect=read),
            patch("worker.media.socket.getaddrinfo", side_effect=[
                [(None, None, None, None, (ip, 443))] for ip in addresses
            ]) as dns,
            patch("worker.media.urllib3.HTTPSConnectionPool", return_value=pool) as create,
        ):
            jobs.run_queue("download", None)
        self.assertEqual(dns.call_count, 4)
        self.assertEqual([call.args[0] for call in create.call_args_list], addresses[1:3])
        self.assertEqual(pool.urlopen.call_count, 3)
        self.assertEqual(pool.close.call_count, 2)
        self.assertEqual(create.call_args.kwargs["assert_hostname"], "pbs.twimg.com")

    def test_r2_connections_are_lane_scoped_and_every_upload_is_read_back(self):
        client = MagicMock()
        data = b"verified bytes"
        client.get_object.side_effect = lambda **_: {"Body": io.BytesIO(data)}
        replica = {
            "backend": "r2", "storage_name": "test", "location_key": "entry",
            "object_sha256": hashlib.sha256(data).hexdigest(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(data)

            def upload(*_):
                media.put(replica, path, "image/jpeg")
                media.put(replica, path, "image/jpeg")
                with self.assertRaisesRegex(ValueError, "checksum"):
                    media.put({**replica, "object_sha256": "0" * 64}, path, "image/jpeg")

            with (
                patch.dict("os.environ", {
                    "R2_ACCOUNT_ID": "a" * 32, "R2_ACCESS_KEY_ID": "fake", "R2_SECRET_ACCESS_KEY": "fake",
                }),
                patch("worker.jobs._run_queue", side_effect=upload),
                patch("worker.media.boto3.client", return_value=client) as create,
            ):
                jobs.run_queue("download", None)
                jobs.run_queue("download", None)
        self.assertEqual(client.upload_file.call_count, 6)
        self.assertEqual(client.get_object.call_count, 6)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(client.close.call_count, 2)

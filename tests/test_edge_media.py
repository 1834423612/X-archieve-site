"""Real isolated PostgreSQL queue and storage lifecycle, synthetic edge transport."""
import json
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import MagicMock, patch

from worker import edge_media, jobs, media
from worker.database import connect
from worker.ingest import ingest_page

CONFIG = {
    "ARCHIVE_STORAGE": "r2", "R2_BUCKET": "private-test",
    "ARCHIVE_MEDIA_WORKER_URL": "https://transfer.example.org",
    "ARCHIVE_MEDIA_WORKER_TOKEN": "test-only-" * 4,
}
SHA = "ab" * 32
STAGE = {"stage": "1" * 32, "sha256": SHA, "bytes": 42, "mime": "image/png", "width": 5, "height": 3}


class EdgeQueue(TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, **CONFIG, ARCHIVE_INTENT_DIR=tmp))
        self.enterContext(patch("worker.jobs.download", side_effect=AssertionError("local CDN")))
        self.enterContext(patch("worker.media.put", side_effect=AssertionError("local R2 PUT")))
        self.s3 = self.enterContext(patch("worker.media.bucket_client")).return_value
        self.s3.head_object.return_value = {
            "ContentLength": 42, "ContentType": "image/png", "ETag": '"abc"',
            "Metadata": {"sha256": SHA, "xmedia": "2"},
        }
        self.request = self.enterContext(patch("worker.edge_media.Client.call", side_effect=self.edge))
        self.conn = self.enterContext(connect())
        self.addCleanup(self.conn.rollback)
        self.db = MagicMock(wraps=self.conn)
        self.db.rollback.side_effect = self.db.commit.side_effect = lambda: None
        ingest_page(self.conn, {"posts": [{
            "id": "89001", "author": {"id": "89000", "avatar": "https://pbs.twimg.com/profile_images/avatar.png",
                                      "banner": "https://pbs.twimg.com/profile_banners/89000/1"},
            "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/a.png"}],
        }]})
        self.job = jobs.claim(self.conn, lane="download")

    def edge(self, action, body):
        if action == "stage":
            return STAGE.copy()
        if action == "discard":
            return {"ok": True}
        return {**body, "etag": "abc"}

    def test_profile_banner_and_post_share_verified_generation(self):
        for _ in range(3):
            jobs.process(self.db, self.job)
            self.job = jobs.claim(self.conn, lane="download")
        self.assertIsNone(self.job)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) n FROM media_variants WHERE state='verified' AND width=5 AND height=3"
        ).fetchone()["n"], 3)
        replica, = self.conn.execute("SELECT * FROM object_replicas").fetchall()
        self.assertRegex(replica["location_key"], rf"^objects/ab/{SHA}/[0-9a-f]{{32}}$")
        self.assertEqual(replica["provider_etag"], "abc")
        usage = Path(__file__).resolve().parents[1] / "scripts" / "media-usage.sql"
        self.assertEqual(self.conn.execute(usage.read_text()).fetchall(),
                         [{"role": "shared", "unique_files": 1, "bytes": 42}])
        self.assertEqual([c.args[0] for c in self.request.call_args_list],
                         ["stage", "publish", "stage", "discard", "stage", "discard"])
        self.assertEqual(list(media.intent_dir(self.conn).iterdir()), [])
        self.s3.head_object.assert_called_once_with(Bucket=CONFIG["R2_BUCKET"], Key=replica["location_key"])
        self.assertEqual(self.conn.execute("SELECT count(*) n FROM jobs WHERE state='succeeded'").fetchone()["n"], 3)

    def test_replaced_source_or_lost_lease_cannot_be_activated(self):
        def replace(action, body):
            if action == "publish":
                self.conn.execute("UPDATE media_variants SET source_url='https://pbs.twimg.com/new.png'")
            return self.edge(action, body)
        self.request.side_effect = replace
        with self.assertRaises(jobs.LostLease):
            jobs.process(self.db, self.job)
        self.assertFalse(self.conn.execute("SELECT FROM object_replicas WHERE state='verified'").fetchone())

    def test_different_bucket_or_bad_receipt_does_not_publish(self):
        self.s3.head_object.return_value["ETag"] = '"wrong"'
        with self.assertRaises(edge_media.EdgeError):
            jobs.process(self.db, self.job)
        self.assertFalse(self.conn.execute("SELECT FROM object_replicas WHERE state='verified'").fetchone())
        self.assertTrue(list(media.intent_dir(self.conn).iterdir()))

    def test_no_transfer_when_token_missing_or_untrusted_url(self):
        with patch.dict(os.environ, ARCHIVE_MEDIA_WORKER_TOKEN=""):
            with self.assertRaises(edge_media.EdgeError):
                jobs.process(self.db, self.job)
        self.conn.execute("UPDATE media_variants SET source_url='https://not-allowed.invalid/img'")
        with self.assertRaises(ValueError):
            jobs.process(self.db, self.job)
        self.request.assert_not_called()

    def test_bad_size_or_mime_fails_closed(self):
        for change in [{"mime":"video/mp4"}, {"bytes":True}, {"sha256":"../bad"}, {"width":-1}]:
            self.request.side_effect = lambda action, body: {**STAGE, **change}
            with self.assertRaises(edge_media.EdgeError):
                jobs.process(self.db, self.job)
        self.assertFalse(self.conn.execute("SELECT FROM object_replicas").fetchone())

    def test_edge_retry_uses_existing_budget_and_redacted_codes(self):
        for code, retryable, state in [("UPSTREAM_429", True, "ready"), ("UPSTREAM_404", False, "paused")]:
            job = self.job
            self.request.side_effect = edge_media.EdgeError(code, retryable, 45)
            with self.assertRaises(edge_media.EdgeError) as ctx:
                jobs.process(self.db, job)
            jobs.handle_failure(self.db, job, ctx.exception)
            row = self.conn.execute("SELECT * FROM jobs WHERE job_id=%s",(job["job_id"],)).fetchone()
            self.assertEqual((row["state"], row["last_error_code"]), (state, "edge_"+code.lower()))
            self.job = jobs.claim(self.conn, lane="download")


class EdgeTransport(TestCase):
    @patch.dict(os.environ, CONFIG)
    def test_control_traffic_only_and_no_redirects(self):
        with patch("worker.edge_media.urllib3.HTTPSConnectionPool") as pool, edge_media.Client() as client:
            resp = pool.return_value.urlopen.return_value
            resp.status = 429
            resp.read.return_value = b"not JSON"
            with self.assertRaises(edge_media.EdgeError) as caught:
                client.call("stage", {"kind":"image"})
            self.assertTrue(caught.exception.retryable)
            params = pool.return_value.urlopen.call_args
            self.assertEqual(params.args, ("POST", "/v2/stage"))
            self.assertFalse(params.kwargs["redirect"])
            self.assertEqual(json.loads(params.kwargs["body"]), {"bucket":"private-test", "kind":"image"})
            self.assertNotIn(CONFIG["ARCHIVE_MEDIA_WORKER_TOKEN"], str(caught.exception))
            self.assertNotIn("cookie", {k.lower() for k in params.kwargs["headers"]})

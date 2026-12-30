"""Real isolated PostgreSQL queue and storage lifecycle, synthetic edge transport."""
import json
import os
import tempfile
from pathlib import Path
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
            "Metadata": {"sha256": SHA, "xmedia": "1"},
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

    def test_video_limit_consistent_with_worker_and_paused_status(self):
        from worker.reader import MEDIA_STATUS

        os.environ.pop("ARCHIVE_MAX_MEDIA_BYTES", None)
        receipt = dict(STAGE, bytes=553946095, mime="video/mp4", duration=1801, codec="h264")
        item = {"media_kind": "video", "source_url": "https://video.twimg.com/ext_tw_video/1/vid/movie.mp4"}
        self.request.side_effect = lambda *_: receipt
        with edge_media.Client() as client:
            self.assertEqual(client.stage(item).inspection[1], receipt["bytes"])
            self.assertEqual(self.request.call_args.args[1]["limit"], 1024 ** 3)
            self.assertEqual(media.max_media_bytes("image"), 512 * 1024 ** 2)
            receipt["bytes"] = 1024 ** 3 + 1
            with self.assertRaises(edge_media.EdgeError):
                client.stage(item)
            with patch.dict(os.environ, ARCHIVE_MAX_MEDIA_BYTES="1234"):
                with self.assertRaises(edge_media.EdgeError):
                    client.stage(item)
                self.assertEqual(self.request.call_args.args[1]["limit"], 1234)
        jobs.handle_failure(self.db, self.job, edge_media.EdgeError("TOO_LARGE"))
        result = self.conn.execute(
            f"SELECT {MEDIA_STATUS} item FROM media_variants mv WHERE variant_id=%s",
            (self.job["media_variant_id"],),
        ).fetchone()
        self.assertEqual(result["item"]["status"], "too_large")
        self.assertIsNone(result["item"]["url"])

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

    def test_publish_and_reuse_have_bounded_remote_database_round_trips(self):
        if not media.Pipeline.is_supported():
            self.skipTest("libpq lacks pipelines")
        samples = []
        for _ in range(3):
            variant = media.variant_info(self.conn, self.job["media_variant_id"])
            with tempfile.TemporaryFile() as log:
                self.conn.pgconn.trace(log.fileno())
                try:
                    jobs._edge_download(self.db, self.job, variant)
                finally:
                    self.conn.pgconn.untrace()
                log.seek(0)
                samples.append(sum(b"\tReadyForQuery" in line or b"\tFlush" in line for line in log))
            self.job = jobs.claim(self.conn, lane="download")
        self.assertIsNone(self.job)
        self.assertEqual(self.conn.execute(
            "SELECT count(*) n FROM media_variants WHERE state='verified'"
        ).fetchone()["n"], 3)
        self.assertLessEqual(samples[0], 9, samples)
        self.assertLessEqual(max(samples[1:]), 4, samples)

    def test_post_rule_added_during_upload_does_not_block_the_same_profile_bytes(self):
        def moderate(action, body):
            if action == "publish":
                self.conn.execute("INSERT INTO media_rules VALUES ('89000',%s) ON CONFLICT DO NOTHING", (SHA,))
            return self.edge(action, body)

        self.request.side_effect = moderate
        for _ in range(3):
            jobs.process(self.db, self.job)
            self.job = jobs.claim(self.conn, lane="download")
        variants = self.conn.execute(
            """SELECT s.post_version_id IS NULL AS profile,v.state,v.object_sha256
               FROM media_variants v JOIN media_slots s USING(slot_id) ORDER BY profile"""
        ).fetchall()
        self.assertEqual(variants[0], {"profile": False, "state": "not_selected", "object_sha256": None})
        self.assertEqual(variants[1:], [{"profile": True, "state": "verified", "object_sha256": SHA}] * 2)

    def test_lease_lost_during_publish_cannot_finish_or_attach(self):
        def replace(action, body):
            if action == "publish":
                self.conn.execute("UPDATE jobs SET lease_owner='other' WHERE job_id=%s", (self.job["job_id"],))
            return self.edge(action, body)

        self.request.side_effect = replace
        with self.assertRaises(jobs.LostLease):
            jobs.process(self.db, self.job)
        self.assertIsNone(self.conn.execute("SELECT FROM media_variants WHERE state='verified'").fetchone())
        self.assertIsNone(self.conn.execute("SELECT FROM jobs WHERE state='succeeded'").fetchone())

    def test_replaced_source_or_lost_lease_cannot_be_activated(self):
        def replace(action, body):
            if action == "publish":
                self.conn.execute("UPDATE media_variants SET source_url='https://pbs.twimg.com/new.png'")
            return self.edge(action, body)
        self.request.side_effect = replace
        with self.assertRaises(jobs.LostLease):
            jobs.process(self.db, self.job)
        self.assertIsNone(self.conn.execute("SELECT FROM object_replicas WHERE state='verified'").fetchone())

    def test_different_bucket_or_bad_receipt_does_not_publish(self):
        self.s3.head_object.return_value["ETag"] = '"wrong"'
        with self.assertRaises(edge_media.EdgeError):
            jobs.process(self.db, self.job)
        self.assertIsNone(self.conn.execute("SELECT FROM object_replicas WHERE state='verified'").fetchone())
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
        for code, retryable, state in [("UPSTREAM_429", True, "ready"), ("UPSTREAM_403", False, "paused")]:
            job = self.job
            self.request.side_effect = edge_media.EdgeError(code, retryable, 45)
            with self.assertRaises(edge_media.EdgeError) as ctx:
                jobs.process(self.db, job)
            jobs.handle_failure(self.db, job, ctx.exception)
            row = self.conn.execute("SELECT * FROM jobs WHERE job_id=%s",(job["job_id"],)).fetchone()
            self.assertEqual((row["state"], row["last_error_code"]), (state, "edge_"+code.lower()))
            self.job = jobs.claim(self.conn, lane="download")

    def test_first_edge_404_releases_lease_and_can_recover_without_direct_download(self):
        job = self.job
        self.request.side_effect = edge_media.EdgeError("UPSTREAM_404")
        with self.assertRaises(edge_media.EdgeError) as raised:
            jobs.process(self.db, job)
        jobs.handle_failure(self.db, job, raised.exception)
        row = self.conn.execute(
            """SELECT state,attempts,last_error_code,lease_owner,lease_until,
                      run_after BETWEEN now()+interval '5 minutes' AND now()+interval '6 minutes' AS delayed
               FROM jobs WHERE job_id=%s""", (job["job_id"],)
        ).fetchone()
        self.assertEqual(row, {"state": "ready", "attempts": 1, "last_error_code": "edge_upstream_404",
                               "lease_owner": None, "lease_until": None, "delayed": True})
        self.conn.execute("UPDATE jobs SET run_after=now()-interval '1 hour' WHERE job_id=%s", (job["job_id"],))
        retry = jobs.claim(self.conn, lane="download")
        self.assertEqual(retry["job_id"], job["job_id"])
        self.request.side_effect = self.edge
        jobs.process(self.db, retry)
        self.assertEqual(self.conn.execute(
            """SELECT j.state,j.attempts,j.last_error_code,v.object_sha256
               FROM jobs j JOIN media_variants v ON j.media_variant_id=v.variant_id
               WHERE j.job_id=%s""", (retry["job_id"],)
        ).fetchone(), {"state": "succeeded", "attempts": 2, "last_error_code": None, "object_sha256": SHA})

    def test_second_media_404_stops_even_with_retry_budget_left(self):
        for error in (edge_media.EdgeError("UPSTREAM_404", retry_after=720), media.UpstreamError(404, 720)):
            job = self.job
            jobs.handle_failure(self.db, job, error)
            result = self.conn.execute(
                """SELECT state,run_after>=now()+interval '12 minutes' AS delayed
                   FROM jobs WHERE job_id=%s""", (job["job_id"],)
            ).fetchone()
            self.assertEqual(result, {"state": "ready", "delayed": True})
            self.conn.execute("UPDATE jobs SET run_after=now()-interval '1 hour' WHERE job_id=%s", (job["job_id"],))
            retry = jobs.claim(self.conn, lane="download")
            self.assertEqual(retry["job_id"], job["job_id"])
            jobs.handle_failure(self.db, retry, error)
            self.assertEqual(self.conn.execute(
                """SELECT j.state,j.attempts,v.object_sha256,v.verified_at FROM jobs j
                   JOIN media_variants v ON v.variant_id=j.media_variant_id WHERE j.job_id=%s""",
                (job["job_id"],)
            ).fetchone(), {"state": "paused", "attempts": 2, "object_sha256": None, "verified_at": None})
            self.job = jobs.claim(self.conn, lane="download")

    def test_cdn_recheck_never_extends_exhausted_budget_or_retries_rejected_media(self):
        for code in ("UPSTREAM_404", "UPSTREAM_410", "INVALID_MEDIA"):
            job = self.job
            if code == "UPSTREAM_404":
                job["max_attempts"] = 1
            jobs.handle_failure(self.db, job, edge_media.EdgeError(code))
            row = self.conn.execute("SELECT state FROM jobs WHERE job_id=%s", (job["job_id"],)).fetchone()
            self.assertEqual(row["state"], "paused")
            self.job = jobs.claim(self.conn, lane="download")

    def test_retry_cannot_resurrect_a_media_variant_withdrawn_during_download(self):
        for state in ("not_selected", "unavailable"):
            job = self.job
            self.conn.execute(
                "UPDATE media_variants SET state=%s,required_for_slot=false WHERE variant_id=%s",
                (state, job["media_variant_id"]),
            )
            jobs.handle_failure(self.db, job, edge_media.EdgeError("UPSTREAM_404"))
            row = self.conn.execute(
                """SELECT v.state, j.state AS job_state, v.verified_at FROM jobs j
                   JOIN media_variants v ON v.variant_id=j.media_variant_id WHERE j.job_id=%s""",
                (job["job_id"],),
            ).fetchone()
            self.assertEqual(row, {"state": state, "job_state": "succeeded", "verified_at": None})
            self.job = jobs.claim(self.conn, lane="download")

    def test_manual_retry_of_an_already_missing_file_does_not_schedule_an_extra_probe(self):
        job = self.job
        job["last_error_code"] = "edge_upstream_404"
        jobs.handle_failure(self.db, job, edge_media.EdgeError("UPSTREAM_404"))
        row = self.conn.execute("SELECT state FROM jobs WHERE job_id=%s", (job["job_id"],)).fetchone()
        self.assertEqual(row["state"], "paused")

    def test_1027_defers_all_edge_downloads_without_spending_attempts(self):
        wait = edge_media.daily_wait(503, b"error code: 1027")
        jobs.handle_failure(self.db, self.job, edge_media.EdgeError("DAILY_LIMIT", True, wait))
        self.assertIsNone(jobs.claim(self.conn, lane="download"))
        row = self.conn.execute(
            "SELECT attempts,state,run_after FROM jobs WHERE job_id=%s", (self.job["job_id"],)
        ).fetchone()
        self.assertEqual((row["attempts"], row["state"]), (0, "ready"))
        self.assertEqual((row["run_after"].hour, row["run_after"].minute), (0, 0))
        self.conn.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '1 second'")
        self.assertIsNotNone(jobs.claim(self.conn, lane="download"))

    def test_direct_rescue_requires_repeated_1102_and_host_permission(self):
        from worker import media_fallback
        with tempfile.TemporaryDirectory() as tmp, patch.object(media_fallback, "STATE", Path(tmp)/"policy"), \
             patch.object(media_fallback, "device", return_value="laptop") as device, \
             patch.object(jobs, "ROOT", Path(tmp)), patch.object(jobs, "download") as download, \
             patch.object(media, "_inspect", return_value=(SHA, 42, "image/png", (5, 3, None, None))), \
             patch.object(media, "put", return_value=None) as put:
            self.request.side_effect = edge_media.EdgeError("RESOURCE_LIMIT", True)
            self.job.update(last_error_code="edge_resource_limit", attempts=2)
            with self.assertRaises(edge_media.EdgeError):
                jobs.process(self.db, self.job)
            media_fallback.configure(2)
            self.assertEqual(media_fallback.limit(), 2)
            device.return_value = "server"
            self.assertEqual(media_fallback.limit(), 0)
            with self.assertRaises(edge_media.EdgeError):
                jobs.process(self.db, self.job)
            device.return_value = "laptop"
            for previous, error in [(None, "RESOURCE_LIMIT"), ("edge_protocol", "RESOURCE_LIMIT"),
                                    ("edge_resource_limit", "BUSY"), ("edge_resource_limit", "AUTH"),
                                    ("edge_resource_limit", "UPSTREAM_429")]:
                self.request.side_effect = edge_media.EdgeError(error, True)
                self.job["last_error_code"] = previous
                with self.assertRaises(edge_media.EdgeError):
                    jobs.process(self.db, self.job)
            download.assert_not_called()
            self.request.side_effect = edge_media.EdgeError("RESOURCE_LIMIT", True)
            jobs.process(self.db, self.job)
            download.assert_called_once()
            put.assert_called_once()
            row = self.conn.execute("SELECT state,payload FROM jobs WHERE job_id=%s",(self.job["job_id"],)).fetchone()
            self.assertEqual((row["state"],row["payload"]["mediaRecovery"]), ("succeeded","edge_resource_limit"))
            media_fallback.configure(0)
            self.assertEqual(media_fallback.limit(), 0)


class EdgeTransport(TestCase):
    @patch.dict(os.environ, CONFIG)
    @patch("worker.cf_limits.time", return_value=86340)
    def test_daily_limit_matches_cloudflare_errors_only(self, _clock):
        with patch("worker.edge_media.urllib3.HTTPSConnectionPool") as pool, edge_media.Client() as client:
            response = pool.return_value.urlopen.return_value
            response.status = 503
            for page in (b"error code: 1027", b'<span class="cf-error-code">1027</span>'):
                response.read.return_value = page
                with self.assertRaises(edge_media.EdgeError) as caught:
                    client.call("stage", {})
                self.assertEqual(caught.exception.code, "edge_daily_limit")
                self.assertEqual(caught.exception.retry_after, 60)
                self.assertFalse(client.cleanup)
            response.read.return_value = b'{"error":{"code":"UPSTREAM","message":"error code: 1027"}}'
            with self.assertRaises(edge_media.EdgeError) as caught:
                client.call("stage", {})
            self.assertEqual(caught.exception.code, "edge_upstream")


    @patch.dict(os.environ, CONFIG)
    def test_channel_reuses_upgrade_and_never_replays_an_uncertain_command(self):
        with media.media_connections(), patch("worker.edge_media.open_channel") as open_ws, \
             patch("worker.edge_media.urllib3.HTTPSConnectionPool") as pool:
            socket = open_ws.return_value
            socket.recv.side_effect = [
                json.dumps({"id": i, "status": 200, "body": STAGE if i % 2 else {"ok": True}})
                for i in range(1, 5)
            ] + [TimeoutError()]
            for _ in range(2):
                with edge_media.Client() as client:
                    client.stage({"source_url": "https://pbs.twimg.com/media/a.png", "media_kind": "image"}).discard()
            with edge_media.Client() as client, self.assertRaises(edge_media.EdgeError):
                client.stage({"source_url": "https://pbs.twimg.com/media/b.png", "media_kind": "image"})
            self.assertEqual(socket.send.call_count, 5)
            self.assertEqual(open_ws.call_count, 1)
            pool.return_value.urlopen.assert_not_called()
            socket.close.assert_called_once()

    @patch.dict(os.environ, CONFIG)
    def test_legacy_endpoint_does_not_repeat_upgrade_for_every_image(self):
        with media.media_connections(), patch("worker.edge_media.open_channel", return_value=None) as upgrade, \
             patch("worker.edge_media.urllib3.HTTPSConnectionPool") as pool:
            response = pool.return_value.urlopen.return_value
            response.status = 200
            response.read.return_value = json.dumps(STAGE).encode()
            for _ in range(3):
                with edge_media.Client() as client:
                    client.stage({"source_url": "https://pbs.twimg.com/media/a.png", "media_kind": "image"})
            self.assertEqual(upgrade.call_count, 1)
            self.assertEqual(pool.return_value.urlopen.call_count, 3)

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
            self.assertEqual(params.args, ("POST", "/v1/stage"))
            self.assertFalse(params.kwargs["redirect"])
            self.assertEqual(json.loads(params.kwargs["body"]), {"bucket":"private-test", "kind":"image"})
            self.assertNotIn(CONFIG["ARCHIVE_MEDIA_WORKER_TOKEN"], str(caught.exception))
            self.assertNotIn("cookie", {k.lower() for k in params.kwargs["headers"]})

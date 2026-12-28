"""An isolated PostgreSQL database, no real Worker or R2 requests."""

import os
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import patch

from worker import edge_media, ingest, jobs, media
from worker.database import connect, service_connections


class ParallelDownloads(TestCase):
    def test_high_concurrency_only_for_configured_worker_and_reserves_api_capacity(
        self,
    ):
        with patch.dict(
            os.environ,
            ARCHIVE_MEDIA_WORKERS="200",
            ARCHIVE_STORAGE="r2",
            ARCHIVE_MEDIA_WORKER_TOKEN="t" * 40,
            ARCHIVE_MEDIA_WORKER_URL="https://example.test",
        ):
            self.assertEqual(jobs.queue_lanes().count("download"), 40)
            with service_connections() as pool:
                self.assertEqual(pool.max_size, 30)
            os.environ["ARCHIVE_MEDIA_WORKERS"] = "24"
            self.assertEqual(jobs.queue_lanes().count("download"), 24)
            os.environ["ARCHIVE_STORAGE"] = "local"
            self.assertEqual(jobs.queue_lanes().count("download"), 4)

    def test_download_claim_uses_ordered_index_and_skips_blocked_or_cooling_jobs(self):
        with connect() as db:
            db.execute("SET LOCAL enable_seqscan=off")
            db.execute("SET LOCAL enable_bitmapscan=off")
            db.execute("SET LOCAL enable_sort=off")
            for key in (
                "normal",
                "interrupted",
                "manual",
                "blocked",
                "cooling",
                "avatar",
            ):
                ingest.queue(
                    db,
                    "download",
                    key,
                    {},
                    priority=10 if key in ("avatar", "blocked", "cooling") else 100,
                )
            db.execute(
                "UPDATE jobs SET state='leased',lease_owner='lost',lease_until=now()-interval '1 min' WHERE dedupe_key='interrupted'"
            )
            db.execute(
                """UPDATE jobs SET payload='{"forceNext":"single"}' WHERE dedupe_key='manual'"""
            )
            db.execute(
                """UPDATE jobs SET payload='{"source":"test"}' WHERE dedupe_key='blocked'"""
            )
            db.execute(
                "INSERT INTO provider_cooldowns VALUES ('test',now()+interval '1 hour')"
            )
            db.execute(
                "UPDATE jobs SET run_after=now()+interval '10 min' WHERE dedupe_key='cooling'"
            )

            class Plans:
                def execute(self, query, params=()):
                    if "candidate AS (" in query.as_string(db):
                        self.plan = db.execute(
                            "EXPLAIN " + query.as_string(db), params
                        ).fetchall()
                    return db.execute(query, params)

            plans = Plans()
            self.assertEqual(
                [jobs.claim(plans, lane="download")["dedupe_key"] for _ in range(4)],
                ["avatar", "manual", "interrupted", "normal"],
            )
            self.assertIn("jobs_download_claim_idx", str(plans.plan))
            self.assertNotIn("Sort Key:", str(plans.plan))
            self.assertIsNone(jobs.claim(db, lane="download"))
            db.rollback()

    def test_stage_does_not_hold_a_database_checkout(self):
        with connect() as conn:
            from unittest.mock import MagicMock

            db = MagicMock(wraps=conn)
            db.commit.side_effect = db.rollback.side_effect = lambda: None
            ingest.ingest_page(
                conn,
                {
                    "posts": [
                        {
                            "id": "5111",
                            "author": {"id": "5110"},
                            "media": [
                                {
                                    "kind": "image",
                                    "url": "https://pbs.twimg.com/media/a.png",
                                }
                            ],
                        }
                    ]
                },
            )
            active = []

            @contextmanager
            def checked():
                active.append(db)
                try:
                    yield db
                finally:
                    active.pop()

            def stage(variant):
                self.assertFalse(active)
                return MagicMock()

            with (
                patch.object(jobs, "connect", checked),
                patch.object(edge_media, "configured", return_value=True),
                patch.object(edge_media, "Client") as client,
                patch.object(jobs, "publish_inspected") as publish,
            ):
                client.return_value.__enter__.return_value.stage.side_effect = stage
                self.assertTrue(jobs.tick(lane="download"))
                publish.assert_called_once()
            conn.rollback()

    def test_new_media_can_pass_a_queue_of_slow_local_recoveries(self):
        from worker.media_queue import DownloadWindow

        window = DownloadWindow(40)
        with connect() as db:
            for key in ("slow", "fresh"):
                ingest.queue(db, "download", key, {}, priority=10 if key == "slow" else 100)
            db.execute(
                "UPDATE jobs SET last_error_code='edge_resource_limit' WHERE dedupe_key='slow'"
            )
            window.idle()
            with window.retry_slot(2) as a, window.retry_slot(2) as b:
                self.assertTrue(a and b)
                window.recovery_started()
                self.assertGreater(window.limit, 2)
                window.idle()
                self.assertGreater(window.limit, 2)
                with window.retry_slot(2) as available:
                    self.assertFalse(available)
                    job = jobs.claim(db, lane="download", allow_recovery=available)
                    self.assertEqual(job["dedupe_key"], "fresh")
            with window.retry_slot(2) as available:
                self.assertTrue(available)
                job = jobs.claim(db, lane="download", allow_recovery=available)
                self.assertEqual(job["dedupe_key"], "slow")
            with window.retry_slot(0) as available:
                self.assertTrue(available)
            db.rollback()

    def test_individual_resource_errors_cannot_stall_all_other_downloads(self):
        from worker.media_queue import DownloadWindow

        window = DownloadWindow(40)
        for _ in range(45):
            window.completed()
        for _ in range(10):
            window.resource_limit()
        self.assertEqual(sum(window.enter() for _ in range(40)), 12)

    def test_worker_pressure_pauses_all_claims_then_recovers_and_idle_polls_shrink(
        self,
    ):
        from worker.media_queue import DownloadWindow

        with patch("worker.media_queue.monotonic", return_value=100) as clock:
            window = DownloadWindow(12)
            for _ in range(20):
                window.completed()
            self.assertEqual(sum(window.enter() for _ in range(13)), 12)
            window.pressure(45)
            window.pressure(5)
            for _ in range(12):
                window.leave()
                window.completed()
            clock.return_value = 144
            self.assertFalse(window.enter())
            clock.return_value = 145
            self.assertEqual(sum(window.enter() for _ in range(12)), 6)
            for _ in range(6):
                window.leave()
            clock.return_value = 160
            window.completed()
            self.assertEqual(sum(window.enter() for _ in range(12)), 7)
            for _ in range(7):
                window.leave()
            window.idle()
            self.assertFalse(window.enter())
            clock.return_value += 3
            self.assertTrue(window.enter())
            self.assertFalse(window.enter())

    def test_publication_overlap_excludes_archive_writers_and_duplicate_content(self):
        with connect() as a, connect() as b:
            media._publication_guard(a, 101, "a" * 64)
            b.execute("SET LOCAL lock_timeout='500ms'")
            media._publication_guard(b, 102, "b" * 64)
            b.rollback()
            self.assertFalse(
                b.execute(
                    "SELECT pg_try_advisory_xact_lock(%s) ok", (ingest.LOCK,)
                ).fetchone()["ok"]
            )
            from psycopg.errors import LockNotAvailable

            for vid, sha in [(102, "a" * 64), (101, "b" * 64)]:
                b.execute("SET LOCAL lock_timeout='100ms'")
                with self.assertRaises(LockNotAvailable):
                    media._publication_guard(b, vid, sha)
                b.rollback()
            a.rollback()
            media._publication_guard(b, 102, "a" * 64)

    def test_worker_connections_reused_only_within_the_lane_and_origin(self):
        with (
            patch.dict(
                os.environ,
                ARCHIVE_STORAGE="r2",
                R2_BUCKET="archive",
                ARCHIVE_MEDIA_WORKER_TOKEN="t" * 40,
                ARCHIVE_MEDIA_WORKER_URL="https://example.test",
            ),
            patch("worker.edge_media.urllib3.HTTPSConnectionPool") as factory,
        ):
            with media.media_connections():
                for _ in range(2):
                    with edge_media.Client():
                        pass
                self.assertEqual(factory.call_count, 1)
                factory.return_value.close.assert_not_called()
                os.environ["ARCHIVE_MEDIA_WORKER_URL"] = "https://other.example.test"
                with edge_media.Client():
                    pass
                self.assertEqual(factory.call_count, 2)
            self.assertEqual(factory.return_value.close.call_count, 2)

    def test_worker_busy_preserves_retry_after(self):
        with (
            patch.dict(
                os.environ,
                ARCHIVE_STORAGE="r2",
                R2_BUCKET="archive",
                ARCHIVE_MEDIA_WORKER_TOKEN="t" * 40,
                ARCHIVE_MEDIA_WORKER_URL="https://example.test",
            ),
            patch("worker.edge_media.urllib3.HTTPSConnectionPool") as factory,
            edge_media.Client() as client,
        ):
            response = factory.return_value.urlopen.return_value
            response.status = 429
            response.headers = {"Retry-After": "30"}
            with self.assertRaises(edge_media.EdgeError) as exc:
                client.call("stage", {})
            self.assertEqual(exc.exception.retry_after, 30)

    def test_edge_resource_limit_and_proxy_failure_are_distinct_from_a_bad_receipt(
        self,
    ):
        with (
            patch.dict(
                os.environ,
                ARCHIVE_STORAGE="r2",
                R2_BUCKET="archive",
                ARCHIVE_MEDIA_WORKER_TOKEN="t" * 40,
                ARCHIVE_MEDIA_WORKER_URL="https://example.test",
            ),
            patch("worker.edge_media.urllib3.HTTPSConnectionPool") as factory,
            edge_media.Client() as client,
        ):
            response = factory.return_value.urlopen.return_value
            for status, body, code in [
                (500, b"error code: 1102", "edge_resource_limit"),
                (502, b"Bad Gateway", "edge_http_502"),
                (200, b"Bad Gateway", "edge_protocol"),
            ]:
                response.status = status
                response.read.return_value = body
                with self.assertRaises(edge_media.EdgeError) as exc:
                    client.call("stage", {})
                self.assertEqual(exc.exception.code, code)
                self.assertEqual(exc.exception.retryable, status != 200)

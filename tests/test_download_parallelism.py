"""An isolated PostgreSQL database, no real Worker or R2 requests."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from unittest import TestCase, skipUnless
from unittest.mock import patch

import psycopg

from worker import edge_media, ingest, jobs, media
from worker.database import connect, service_connections


class ParallelDownloads(TestCase):
    @skipUnless(jobs.Pipeline.is_supported(), "requires libpq pipeline support")
    def test_page_commit_releases_guard_and_rolls_back_failed_pipeline(self):
        with connect() as db, connect() as reader:
            db.execute("CREATE TEMP TABLE page_results (id integer PRIMARY KEY)")
            db.commit()
            # A completed page releases the writer before its session is returned.
            with jobs._page_pipeline(db):
                ingest.guard(db)
                db.execute("INSERT INTO page_results VALUES (1)")
            self.assertTrue(reader.execute(
                "SELECT pg_try_advisory_xact_lock(%s) ok", (ingest.LOCK,)
            ).fetchone()["ok"])
            reader.rollback()
            # A pending error aborts the *whole* transaction, including earlier statements.
            with self.assertRaises(psycopg.errors.UniqueViolation), jobs._page_pipeline(db):
                ingest.guard(db)
                db.execute("INSERT INTO page_results VALUES (2)")
                db.execute("INSERT INTO page_results VALUES (1)")
            db.rollback()
            with self.assertRaises(jobs.LostLease), jobs._page_pipeline(db):
                db.execute("INSERT INTO page_results VALUES (3)")
                raise jobs.LostLease()
            db.rollback()
            self.assertEqual(db.execute("SELECT id FROM page_results").fetchall(), [{"id": 1}])

    def test_high_concurrency_only_for_configured_worker_and_reserves_api_capacity(
        self,
    ):
        with patch.dict(
            os.environ,
            ARCHIVE_MEDIA_WORKERS="200",
            ARCHIVE_SOURCE_WORKERS="24",
            ARCHIVE_POOL_WORKERS="6",
            ARCHIVE_STORAGE="r2",
            ARCHIVE_MEDIA_WORKER_TOKEN="t" * 40,
            ARCHIVE_MEDIA_WORKER_URL="https://example.test",
        ):
            lanes = jobs.queue_lanes()
            self.assertEqual(lanes.count("download"), 40)
            self.assertEqual(lanes.count("source"), 24)
            self.assertNotIn("archive", lanes)
            with service_connections() as pool:
                self.assertEqual(pool.max_size, 78)
            with patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="28", ARCHIVE_POOL_WORKERS="12"):
                self.assertEqual(jobs.queue_lanes().count("source"), 28)
                with service_connections() as pool:
                    self.assertEqual(pool.max_size, 84)
            with (
                patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="28", ARCHIVE_POOL_WORKERS="32"),
                service_connections() as pool,
            ):
                from worker.media_queue import media_session_limit

                self.assertEqual(pool.max_size, 84)
                self.assertEqual(media_session_limit(), 4)
            os.environ["ARCHIVE_MEDIA_WORKERS"] = "24"
            self.assertEqual(jobs.queue_lanes().count("download"), 24)
            os.environ["ARCHIVE_STORAGE"] = "local"
            self.assertEqual(jobs.queue_lanes().count("download"), 4)

    def test_source_and_pool_workers_have_independent_bounds_and_defaults(self):
        with (
            patch.dict(os.environ, ARCHIVE_MEDIA_WORKERS="0"),
            patch.object(jobs.pool_client, "enabled", return_value=True),
            patch.object(jobs, "secondary_origin", return_value=None),
        ):
            os.environ.pop("ARCHIVE_SOURCE_WORKERS", None)
            os.environ.pop("ARCHIVE_POOL_WORKERS", None)
            self.assertEqual(jobs.queue_lanes(), ["archive", "export", "pool", "pool"])
            os.environ.update(ARCHIVE_SOURCE_WORKERS="-1", ARCHIVE_POOL_WORKERS="0")
            self.assertEqual(jobs.queue_lanes(), ["archive", "export", "pool"])
            os.environ.update(ARCHIVE_SOURCE_WORKERS="123", ARCHIVE_POOL_WORKERS="87")
            self.assertEqual(
                jobs.queue_lanes(), ["archive"] + ["source"] * 27 + ["export"] + ["pool"] * 32
            )
            with connect() as db:
                ingest.queue(db, "download", "shared-download", {})
                self.assertIsNone(jobs.claim(db, lane="source"))
                self.assertIsNone(jobs.claim(db, lane="pool"))
                self.assertEqual(jobs.claim(db, lane="archive")["dedupe_key"], "shared-download")
                db.rollback()

    def test_live_author_lease_survives_a_different_process_using_one_source_lane(self):
        with (
            patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="1"),
            patch.object(jobs.pool_client, "enabled", return_value=False),
            patch.object(jobs, "secondary_origin", return_value=None),
            connect() as db,
        ):
            for key in ("original", "renamed"):
                ingest.queue(
                    db, "timeline", key,
                    {"source": "fxembed", "handle": key, "userId": "8110", "scope": key},
                )
            first = jobs.claim(db, lane="source")
            self.assertIsNotNone(first)
            self.assertIsNone(jobs.claim(db, lane="source"))
            db.execute(
                "UPDATE jobs SET lease_until=now()-interval '1 minute' WHERE job_id=%s",
                (first["job_id"],),
            )
            resumed = jobs.claim(db, lane="source")
            self.assertEqual(resumed["job_id"], first["job_id"])
            self.assertGreater(resumed["lease_token"], first["lease_token"])
            with self.assertRaises(jobs.LostLease):
                jobs.fence(db, first)
            db.rollback()

    def test_article_turns_do_not_starve_posts_or_jump_manual_tasks(self):
        with connect() as db:
            for key, route, priority, extra in (
                ("normal", "statuses", 100, {}), ("longform", "articles", 140, {}),
                ("manual", "media", 120, {"forceNext": "single"}),
                ("another", "articles", 140, {}),
            ):
                ingest.queue(db, "timeline", key,
                             {"source": "fxembed", "handle": key, "scope": key,
                              "profileRoute": route, **extra}, priority=priority)
            first = jobs.claim(db, lane="source", prefer_articles=True)
            self.assertEqual(first["dedupe_key"], "manual")
            article = jobs.claim(db, lane="source", prefer_articles=True)
            self.assertEqual(article["payload"]["profileRoute"], "articles")
            regular = jobs.claim(db, lane="source", prefer_articles=False)
            self.assertEqual(regular["dedupe_key"], "normal")
            # When only articles remain regular workers take them too.
            self.assertEqual(jobs.claim(db, lane="source")["payload"]["profileRoute"], "articles")
            db.rollback()

    def test_busy_readers_leave_shared_media_lock_available(self):
        with connect() as db, connect() as media:
            jobs.claim(db, lane="source", shared_claim=True)
            self.assertTrue(media.execute(
                "SELECT pg_try_advisory_xact_lock_shared(%s) AS ok", (ingest.LOCK,)
            ).fetchone()["ok"])
            self.assertFalse(media.execute(
                "SELECT pg_try_advisory_xact_lock(735399406) AS ok"
            ).fetchone()["ok"])

    def test_empty_pool_scans_are_shared_until_the_next_poll(self):
        stopped = threading.Event()
        with (
            patch.object(jobs, "_pool_idle_until", 0, create=True),
            patch.object(jobs, "monotonic", return_value=100) as clock,
            patch.object(jobs, "claim", return_value=None) as claim,
        ):
            for _ in range(6):
                self.assertFalse(jobs.tick(lane="pool", stopped=stopped))
            self.assertEqual(claim.call_count, 1)
            clock.return_value += 3
            self.assertFalse(jobs.tick(lane="pool", stopped=stopped))
            self.assertEqual(claim.call_count, 2)
            self.assertFalse(jobs.tick(lane="pool"))
            self.assertEqual(claim.call_count, 3)

    def test_pool_workers_share_one_committed_claim_for_six_waiters(self):
        start, running = threading.Barrier(6), threading.Barrier(6)
        stopped = threading.Event()
        committed = threading.Event()
        seen = []

        @contextmanager
        def connection():
            with connect() as db:
                yield db
            committed.set()

        def lease(db, *, pool_slots=1, **kwargs):
            return [{"job_type": "timeline", "payload": {}, "job_id": i} for i in range(pool_slots)]

        def run(db, job, *, pool):
            seen.append((job["job_id"], pool, committed.is_set()))
            running.wait(timeout=4)

        def work():
            start.wait(timeout=4)
            return jobs.tick(lane="pool", stopped=stopped)

        with (
            patch.dict(os.environ, ARCHIVE_POOL_WORKERS="6"),
            patch.object(jobs, "_pool_idle_until", 0),
            patch.object(jobs, "connect", connection),
            patch.object(jobs, "claim", side_effect=lease) as claims,
            patch.object(jobs, "process_mirror", side_effect=run),
            ThreadPoolExecutor(6) as pool,
        ):
            tasks = [pool.submit(work) for _ in range(6)]
            self.assertTrue(all(t.result(timeout=6) for t in tasks))
            self.assertEqual(sorted(seen), [(i, True, True) for i in range(6)])
            self.assertEqual(claims.call_count, 1)

    def test_six_waiters_share_checkout_failure_even_during_shutdown(self):
        def unavailable():
            if checkout.call_count == 1:
                with jobs._pool_claim:
                    self.assertTrue(jobs._pool_claim.wait_for(lambda: len(jobs._pool_waiters) == 6, 4))
                if stopping:
                    stopped.set()
            raise jobs.OperationalError("checkout failed")

        for stopping in (False, True):
            stopped = threading.Event()
            with (
                self.subTest(stopping=stopping),
                patch.dict(os.environ, ARCHIVE_POOL_WORKERS="6"),
                patch.object(jobs, "_pool_idle_until", 0),
                patch.object(jobs, "connect", side_effect=unavailable) as checkout,
                ThreadPoolExecutor(6) as pool,
            ):
                tasks = [pool.submit(jobs._take_pool_job, stopped) for _ in range(6)]
                for task in tasks:
                    with self.assertRaisesRegex(jobs.OperationalError, "checkout failed"):
                        task.result(timeout=6)
                self.assertEqual(checkout.call_count, 1)
                self.assertFalse(jobs._pool_waiters)

    def test_pool_stop_rolls_back_pending_batch_before_distribution(self):
        stopped = threading.Event()

        def lease(*args, **kwargs):
            stopped.set()
            return [{"job_type": "timeline"}]

        with (
            patch.object(jobs, "_pool_idle_until", 0),
            patch.object(jobs, "connect") as connection,
            patch.object(jobs, "claim", side_effect=lease),
            patch.object(jobs, "process_mirror") as run,
        ):
            self.assertFalse(jobs.tick(lane="pool", stopped=stopped))
            connection.return_value.__enter__.return_value.rollback.assert_called_once()
            run.assert_not_called()

    def test_empty_source_workers_share_due_scans_and_skip_redundant_claims(self):
        stopped = threading.Event()
        with (
            patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="10"),
            patch.object(jobs, "_next_schedule", 0, create=True),
            patch.object(jobs, "monotonic", return_value=100) as clock,
            patch.object(jobs, "schedule", wraps=jobs.schedule) as schedule,
            patch.object(jobs.reply_queue, "dispatch", return_value=None) as replies,
            patch.object(jobs, "claim", wraps=jobs.claim) as claim,
            ThreadPoolExecutor(10) as pool,
        ):
            work = [pool.submit(jobs.tick, lane="source", stopped=stopped) for _ in range(10)]
            for task in work:
                self.assertFalse(task.result(5))
            self.assertEqual(schedule.call_count, 1)
            # At most two concurrent checkouts. Claims already in flight
            # finish normally, later workers share their empty result.
            self.assertGreaterEqual(claim.call_count, 1)
            self.assertLessEqual(claim.call_count, 2)
            self.assertEqual(replies.call_count, 1)
            clock.return_value = 100.5
            jobs.tick(lane="archive", stopped=stopped)
            jobs.tick(lane="source", stopped=stopped)
            self.assertEqual(schedule.call_count, 2)
            jobs.tick(lane="source")
            jobs.tick(lane="all", stopped=stopped)
            self.assertEqual(schedule.call_count, 4)

    def test_rolled_back_schedule_can_be_retried_immediately(self):
        @contextmanager
        def disconnected():
            with connect() as db:
                yield db
                raise jobs.OperationalError("commit failed")

        stopped = threading.Event()
        with (
            patch.dict(os.environ, ARCHIVE_SOURCE_WORKERS="10"),
            patch.object(jobs, "_next_schedule", 0, create=True),
            patch.object(jobs, "monotonic", return_value=100),
            patch.object(jobs, "schedule", return_value=None) as schedule,
            patch.object(jobs, "claim", return_value=None) as claim,
        ):
            with patch.object(jobs, "connect", disconnected), self.assertRaises(jobs.OperationalError):
                jobs.tick(lane="source", stopped=stopped)
            claim.side_effect = lambda *args, **kwargs: stopped.set()
            jobs.tick(lane="source", stopped=stopped)
            stopped.clear()
            claim.side_effect = None
            jobs.tick(lane="source", stopped=stopped)
            jobs.tick(lane="source", stopped=stopped)
            self.assertEqual(schedule.call_count, 3)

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

"""No external requests. Exercise source wakeups across idle and in-flight scans."""

import os
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, queue_wakeup


class SourceWakeup(TestCase):
    def setUp(self):
        self.stop = threading.Event()
        self.enterContext(patch.object(queue_wakeup, "_fresh", False))
        self.enterContext(patch.object(queue_wakeup, "_batch_size", 0))
        self.enterContext(patch.object(queue_wakeup, "_claim_pending", False))
        self.enterContext(
            patch.dict(
                os.environ, ARCHIVE_SOURCE_WORKERS="10", ARCHIVE_POOL_WORKERS="1"
            )
        )
        self.enterContext(patch.object(jobs, "_pool_idle_until", 0))
        self.enterContext(patch.object(jobs, "_next_schedule", 0))
        self.enterContext(patch.object(jobs, "monotonic", return_value=1234))
        self.enterContext(patch.object(jobs, "schedule", return_value=None))
        self.enterContext(patch.object(jobs, "_maintenance_due", return_value=False))
        self.enterContext(patch.object(jobs.queue_metrics, "flush"))

    def take(self, lane):
        return jobs._take_job(lane, self.stop, False, True)[0]

    def test_new_submission_claims_before_one_background_scan_without_cancelling_it(self):
        queue_wakeup.notify()
        with patch.object(jobs, "claim", return_value={"job_id": 91, "priority": jobs.FIRST_CAPTURE}) as claim:
            self.assertEqual(self.take("source")["job_id"], 91)
            jobs.schedule.assert_not_called()
            self.assertTrue(claim.call_args.kwargs["shared_claim"])
            # More submissions while first reads are still being drained
            # must not continually postpone the next maintenance pass.
            queue_wakeup.notify()
            self.take("source")
            jobs.schedule.assert_called_once()
        queue_wakeup.exhausted(queue_wakeup.generation())

    def test_background_wave_wakes_readers_without_simulating_a_submission(self):
        queue_wakeup.exhausted(queue_wakeup.generation())
        before = queue_wakeup.generation()
        queue_wakeup.notify(first_read=False)
        self.assertNotEqual(queue_wakeup.generation(), before)
        with queue_wakeup.available("source"), queue_wakeup.available("pool"):
            self.assertFalse(queue_wakeup.sharing())
            self.assertFalse(queue_wakeup.claim_first())

    def test_announcement_invalidates_every_empty_lane_without_hiding_another_job(self):
        with patch.object(jobs, "claim", return_value=None) as claims:
            for lane in ["source", "pool"] * 4:
                self.assertIsNone(self.take(lane))
            self.assertEqual(claims.call_count, 2)
            # Archive lanes may have media even if the pure source lane was empty.
            self.assertIsNone(self.take("archive"))
            self.assertEqual(claims.call_count, 3)
            queue_wakeup.notify()
            claims.side_effect = [{"job_id": 1}, [{"job_id": 2}], {"job_id": 3}]
            self.assertEqual(self.take("source")["job_id"], 1)
            self.assertEqual(self.take("pool")["job_id"], 2)
            self.assertEqual(self.take("source")["job_id"], 3)

    def test_notify_during_empty_claim_survives_until_next_poll(self):
        def racing(*args, **kwargs):
            queue_wakeup.notify()

        for lane in ("source", "pool"):
            with (
                self.subTest(lane=lane),
                patch.object(jobs, "claim", side_effect=racing) as claim,
            ):
                self.assertIsNone(self.take(lane))
                self.assertIsNone(self.take(lane))
                self.assertEqual(claim.call_count, 2)

    def test_waiter_after_submission_does_not_inherit_an_old_pool_miss(self):
        scanning = threading.Event()
        resume = threading.Event()

        def lease(*args, **kwargs):
            if scanning.is_set():
                return [{"job_id": 42}]
            scanning.set()
            self.assertTrue(resume.wait(3))
            return []

        with (
            patch.object(jobs, "claim", side_effect=lease),
            ThreadPoolExecutor(2) as threads,
        ):
            old = threads.submit(self.take, "pool")
            self.assertTrue(scanning.wait(3))
            queue_wakeup.notify()
            new = threads.submit(self.take, "pool")
            try:
                with jobs._pool_claim:
                    self.assertTrue(
                        jobs._pool_claim.wait_for(
                            lambda: len(jobs._pool_waiters) == 2, 2
                        )
                    )
            finally:
                resume.set()
            self.assertIsNone(old.result(3))
            self.assertEqual(new.result(3)["job_id"], 42)

    def test_large_submissions_share_capacity_without_serializing_each_first_read(self):
        with queue_wakeup.available("pool") as old, queue_wakeup.available("source"):
            queue_wakeup.notify(batch_size=2)
            self.assertEqual(queue_wakeup.pool_capacity(12), 1)
            queue_wakeup.notify(batch_size=10)
            queue_wakeup.exhausted(old)
            self.assertEqual(queue_wakeup.pool_capacity(12), 6)
            self.assertEqual(queue_wakeup.pool_capacity(2), 2)
            queue_wakeup.notify(first_read=False)
            self.assertEqual(queue_wakeup.pool_capacity(12), 6)
            self.assertTrue(queue_wakeup.claim_first())
            self.assertFalse(queue_wakeup.claim_first())
            queue_wakeup.exhausted(queue_wakeup.generation())
            self.assertEqual(queue_wakeup.pool_capacity(12), 12)
            queue_wakeup.notify(batch_size=4)
            self.assertEqual(queue_wakeup.pool_capacity(12), 2)
        with queue_wakeup.available("pool"):
            self.assertEqual(queue_wakeup.pool_capacity(12), 12)

    def test_new_pair_uses_single_pool_lease_while_official_reader_is_ready(self):
        official = threading.Event()
        resume = threading.Event()
        sizes = []

        def lease(db, *, lane, pool_slots=None, **kwargs):
            if lane == "source":
                official.set()
                self.assertTrue(resume.wait(3))
                return {"priority": jobs.FIRST_CAPTURE}
            sizes.append(pool_slots)
            return [{"priority": jobs.FIRST_CAPTURE} for _ in range(pool_slots)]

        with (
            patch.dict(os.environ, ARCHIVE_POOL_WORKERS="2"),
            patch.object(jobs, "claim", side_effect=lease),
            ThreadPoolExecutor(3) as threads,
        ):
            queue_wakeup.notify()
            source = threads.submit(self.take, "source")
            self.assertTrue(official.wait(3))
            try:
                claimed = list(threads.map(self.take, ("pool", "pool")))
                self.assertTrue(all(claimed))
                self.assertEqual(sizes, [1, 1])
            finally:
                resume.set()
            self.assertTrue(source.result(3))
            # Once the official reader is busy, one checkout fills both pool slots.
            self.assertTrue(all(list(threads.map(self.take, ("pool", "pool")))))
            self.assertEqual(sizes, [1, 1, 2])

    def test_older_miss_cannot_end_new_sharing_and_one_sided_miss_releases_it(self):
        queue_wakeup.notify()
        with queue_wakeup.available("pool"), queue_wakeup.available("archive"):
            self.assertTrue(queue_wakeup.sharing())
            with patch.object(
                jobs, "claim", side_effect=lambda *args, **kwargs: queue_wakeup.notify()
            ):
                self.assertIsNone(self.take("pool"))
            self.assertTrue(queue_wakeup.sharing())
            with patch.object(jobs, "claim", return_value=None):
                self.assertIsNone(self.take("source"))
            self.assertFalse(queue_wakeup.sharing())

    def test_two_source_readers_can_check_out_at_once(self):
        entered = threading.Barrier(2, timeout=3)

        def lease(*args, **kwargs):
            return {"job_id": entered.wait()}

        with (
            patch.object(jobs, "claim", side_effect=lease),
            ThreadPoolExecutor(2) as threads,
        ):
            self.assertEqual(
                {r["job_id"] for r in threads.map(self.take, ["source", "source"])},
                {0, 1},
            )

    def test_idle_loop_wakes_immediately_even_if_submission_arrives_before_wait(self):
        for lane in ("source", "pool", "archive", "mirror"):
            stop = threading.Event()
            awake = threading.Event()

            def run(*args, awake=awake, stop=stop, **kwargs):
                if awake.is_set():
                    stop.set()
                    return True
                queue_wakeup.notify()
                awake.set()
                return False

            with (
                self.subTest(lane=lane),
                patch.object(jobs, "tick", side_effect=run) as tick,
                ThreadPoolExecutor(1) as threads,
            ):
                worker = threads.submit(jobs._run_queue, lane, stop)
                try:
                    self.assertTrue(stop.wait(1))
                    worker.result(1)
                    self.assertEqual(tick.call_count, 2)
                finally:
                    stop.set()

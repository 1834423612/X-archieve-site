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
        self.schedule = jobs.schedule
        self.enterContext(patch.object(jobs, "schedule", return_value=None))
        self.enterContext(patch.object(jobs, "_maintenance_due", return_value=False))
        self.enterContext(patch.object(jobs.queue_metrics, "flush"))

    def take(self, lane):
        return jobs._take_job(lane, self.stop, False, True)[0]

    def test_deadline_only_reopens_a_reader_of_the_right_lane(self):
        with patch.object(queue_wakeup, "_deadlines", {}), patch.object(queue_wakeup, "monotonic") as clock:
            start = queue_wakeup.generation()
            clock.return_value = 12
            queue_wakeup.after("source", 1.01)
            queue_wakeup.after("source", 1.03)
            for _ in range(2000):
                queue_wakeup.after("pool", 2)
            self.assertEqual(len(queue_wakeup._deadlines["pool"]), 1)
            clock.return_value = 13
            self.assertFalse(queue_wakeup.wait(start, self.stop, 0, lane="source"))
            clock.return_value = 13.1
            self.assertFalse(queue_wakeup.wait(start, self.stop, 0, lane="pool"))
            self.assertTrue(queue_wakeup.wait(start, self.stop, 0, lane="archive"))
            self.assertFalse(queue_wakeup.wait(start, self.stop, 0, lane="source"))
            clock.return_value = 14
            self.assertTrue(queue_wakeup.wait(start, self.stop, 0, lane="pool"))
            self.assertEqual(start, queue_wakeup.generation())
            self.assertFalse(queue_wakeup.sharing())

    def test_deadline_during_inflight_miss_cannot_poison_the_next_claim(self):
        def missed(*args, **kwargs):
            jobs._deadline_due("source")
            return None

        with patch.object(jobs, "claim", side_effect=missed) as claim:
            self.assertIsNone(self.take("source"))
            claim.side_effect = None
            claim.return_value = {"job_id": 19}
            self.assertEqual(self.take("source")["job_id"], 19)

    def test_profile_only_reader_wakes_a_supported_listing_after_commit(self):
        from worker import source_registry

        with (patch.object(queue_wakeup, "_deadlines", {}),
              patch.object(queue_wakeup, "monotonic", return_value=400.0),
              patch.object(jobs.pool_client, "enabled", return_value=True),
              patch.dict(os.environ, ARCHIVE_POOL_ARTICLES="0")):
            generation = queue_wakeup.generation()
            restricted = source_registry.validate({"version": 1, "sources": [
                {"id": "official", "operations": ["profile"]},
            ]})
            with patch.object(source_registry, "installed", return_value=restricted):
                jobs._listing_ready("source", "articles")
                self.assertFalse(queue_wakeup.wait(generation, self.stop, 0, lane="pool"))
                for _ in range(50):
                    jobs._listing_ready("source", "replies")
                self.assertTrue(queue_wakeup.wait(generation, self.stop, 0, lane="pool"))
                self.assertFalse(queue_wakeup.wait(generation, self.stop, 0, lane="pool"))
                self.assertFalse(queue_wakeup.wait(generation, self.stop, 0, lane="source"))

            with patch.object(jobs, "claim", return_value=None) as scan:
                self.assertIsNone(self.take("source"))
                scan.return_value = {"job_id": 3}
                # A second direct reader can now take the listing.
                jobs._listing_ready("source", "statuses")
                self.assertEqual(self.take("source")["job_id"], 3)
            self.assertEqual(queue_wakeup.generation(), generation)

    def test_sparse_checkpoint_reawakens_before_the_normal_idle_poll(self):
        for lane in ("source", "pool", "archive", "mirror"):
            stopped = threading.Event()
            def poll(lane=lane, stopped=stopped, **kwargs):
                if poll.called:
                    stopped.set()
                    return True
                poll.called = True
                queue_wakeup.after(lane, 0.06)
                return False
            poll.called = False
            with (self.subTest(lane=lane), patch.object(queue_wakeup, "_deadlines", {}),
                  patch.object(jobs, "tick", side_effect=poll), patch.object(jobs, "_pool_idle_until", 1236.5),
                  ThreadPoolExecutor(1) as threads):
                task = threads.submit(jobs._run_queue, lane, stopped)
                try:
                    self.assertTrue(stopped.wait(0.8))
                    task.result(1)
                finally:
                    stopped.set()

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

    def test_timer_shares_new_heads_with_idle_pool_and_wakes_it_before_poll_expiry(self):
        from contextlib import nullcontext

        from worker.database import connect

        with (
            connect() as db,
            patch.object(jobs, "connect", return_value=nullcontext(db)),
            patch.object(jobs, "schedule", self.schedule),
            patch.object(jobs.pool_client, "enabled", return_value=True),
            patch.object(jobs.reply_queue, "dispatch", return_value=None),
            queue_wakeup.available("pool"),
            queue_wakeup.available("pool"),
        ):
            db.execute("""INSERT INTO targets(handle,source,state,user_id,next_sync)
                          SELECT 'timer'||i,'fxembed','waiting',i::text,now() FROM generate_series(1,4) i""")
            # A pool miss just happened. The scheduler sees the next four
            # timers in its own transaction, ahead of all other readers.
            self.assertIsNone(self.take("pool"))
            self.assertIsNotNone(self.take("source"))
            self.assertIsNotNone(self.take("source"))
            self.assertIsNone(self.take("source"))
            self.assertIsNotNone(self.take("pool"))
            self.assertIsNotNone(self.take("pool"))
            self.assertIsNone(self.take("source"))
            self.assertEqual(db.execute("""SELECT count(DISTINCT payload->>'handle') n FROM jobs
                WHERE state='leased'""").fetchone()["n"], 4)
            db.rollback()

    def test_timer_does_not_let_first_pool_batch_take_every_new_account(self):
        from contextlib import nullcontext

        from worker.database import connect

        with (
            connect() as db,
            patch.object(jobs, "connect", return_value=nullcontext(db)),
            patch.object(jobs, "schedule", self.schedule),
            patch.object(jobs.pool_client, "enabled", return_value=True),
            patch.object(jobs.reply_queue, "dispatch", return_value=None),
            queue_wakeup.available("pool"),
            queue_wakeup.available("pool"),
        ):
            db.execute("""INSERT INTO targets(handle,source,state,user_id,next_sync)
                          SELECT 'timer'||i,'fxembed','waiting',i::text,now() FROM generate_series(1,4) i""")
            self.assertIsNotNone(self.take("source"))
            batch = jobs.claim(db, lane="pool", pool_slots=12)
            self.assertEqual(len(batch), 2)
            self.assertIsNotNone(self.take("source"))
            self.assertFalse(db.execute("SELECT FROM jobs WHERE payload ? 'timerTurn'").fetchone())
            db.rollback()

    def test_timer_yields_a_cold_preferred_head_then_releases_if_the_pool_cannot_use_it(self):
        from contextlib import nullcontext

        from worker.database import connect

        for gated in (False, True):
            with (
                self.subTest(gated=gated),
                connect() as db,
                patch.object(jobs, "connect", return_value=nullcontext(db)),
                patch.object(jobs, "schedule", self.schedule),
                patch.object(jobs.pool_client, "enabled", return_value=True),
                patch.object(jobs.reply_queue, "dispatch", return_value=None),
                patch.object(jobs, "_next_schedule", 0),
                patch.object(jobs, "_source_idle", None),
                queue_wakeup.available("pool"),
            ):
                db.execute("""INSERT INTO targets(handle,source,state,user_id,next_sync)
                              VALUES ('cold','fxembed','waiting','33',now())""")
                db.execute("""INSERT INTO timeline_health(source,route,pagination,level,retry_at)
                    VALUES ('official','replies',false,4,now()+interval '5 minutes')""")
                self.assertIsNone(self.take("source"))
                if gated:
                    # Pool cooldown received after the scheduler committed.
                    db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed_pool:replies',now()+interval '2 minutes')")
                    self.assertIsNone(self.take("pool"))
                    self.assertIsNotNone(self.take("source"))
                else:
                    self.assertEqual(self.take("pool")["payload"]["handle"], "cold")
                db.rollback()

    def test_timer_hint_never_blocks_manual_or_expired_work_or_a_late_cooldown(self):
        from worker.database import connect

        with (connect() as db, patch.object(jobs.pool_client, "enabled", return_value=True),
              patch.object(jobs.reply_queue, "dispatch", return_value=None)):
            for state in ("manual", "expired", "paced", "direct_cold", "busy"):
                with self.subTest(state=state), db.transaction(force_rollback=True):
                    db.execute("""INSERT INTO targets(handle,source,state,user_id,next_sync)
                                  VALUES ('timer','fxembed','waiting','33',now())""")
                    timers = []
                    if state == "busy":
                        self.schedule(db, maintenance=False, timers=timers)
                        self.assertFalse(db.execute("SELECT FROM jobs WHERE payload ? 'timerTurn'").fetchone())
                    else:
                        with queue_wakeup.available("pool"), patch.object(queue_wakeup, "_pool_turn", state != "direct_cold"):
                            self.schedule(db, maintenance=False, timers=timers)
                    self.assertEqual(len(timers), 1)
                    if state == "manual":
                        db.execute("""UPDATE jobs SET payload=payload||'{"forceNext":"single"}'::jsonb""")
                    if state == "expired":
                        db.execute("UPDATE jobs SET created_at=now()-interval '2 seconds'")
                    if state in ("paced", "direct_cold"):
                        provider = "fxembed_pool:pace:replies" if state == "paced" else "fxembed"
                        db.execute("INSERT INTO provider_cooldowns VALUES (%s,now()+interval '60 seconds')", (provider,))
                    if state == "direct_cold":
                        task, = jobs.claim(db, lane="pool", pool_slots=12)
                    else:
                        task = jobs.claim(db, lane="source", share_timers=True)
                    self.assertIsNotNone(task)
                    self.assertNotIn("timerTurn", task["payload"])
                    self.assertNotIn("forceNext", task["payload"])

    def test_background_wave_wakes_readers_without_simulating_a_submission(self):
        queue_wakeup.exhausted(queue_wakeup.generation())
        before = queue_wakeup.generation()
        queue_wakeup.notify(first_read=False)
        self.assertNotEqual(queue_wakeup.generation(), before)
        with queue_wakeup.available("source"), queue_wakeup.available("pool"):
            self.assertFalse(queue_wakeup.sharing())
            self.assertFalse(queue_wakeup.claim_first())

    def test_staggered_misses_share_cold_polls_but_commit_hints_and_first_reads_cut_in(self):
        # After a burst the readers can be nearly uniformly spread across
        # their three-second fallback interval. Only the first miss is hot.
        with patch.object(jobs, "claim", return_value=None) as claims:
            for n in range(30):
                jobs.monotonic.return_value = 1250 + n / 10
                self.assertIsNone(self.take("source"))
            self.assertEqual(claims.call_count, 2)
            # A timer from another process is discovered within one normal poll.
            jobs.monotonic.return_value = 1253
            claims.return_value = {"job_id": 1}
            self.assertEqual(self.take("source")["job_id"], 1)
            claims.return_value = None
            self.assertIsNone(self.take("source"))
            jobs.monotonic.return_value += 0.51
            self.assertIsNone(self.take("source"))
            self.assertEqual(claims.call_count, 5)
            jobs._deadline_due("source")
            claims.return_value = {"job_id": 2}
            self.assertEqual(self.take("source")["job_id"], 2)
            claims.return_value = None
            self.assertIsNone(self.take("source"))
            jobs.monotonic.return_value += 0.51
            self.assertIsNone(self.take("source"))
            queue_wakeup.notify()
            claims.return_value = {"job_id": 3}
            self.assertEqual(self.take("source")["job_id"], 3)

    def test_late_empty_direct_scan_cannot_park_a_successful_burst(self):
        entered, release = threading.Event(), threading.Event()

        def lease(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                self.assertTrue(release.wait(4))
                return None
            return {"job_id": 1}

        with patch.object(jobs, "claim", side_effect=lease), ThreadPoolExecutor(2) as workers:
            first = workers.submit(self.take, "source")
            try:
                self.assertTrue(entered.wait(4))
                self.assertTrue(workers.submit(self.take, "source").result(3))
            finally:
                release.set()
            self.assertIsNone(first.result(3))
            self.assertTrue(self.take("source"))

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

    def test_continuation_commit_supersedes_an_in_flight_pool_miss_only(self):
        first = queue_wakeup.generation()

        def raced(*args, **kwargs):
            jobs._pool_page_committed()
            return []

        with patch.object(jobs, "claim", side_effect=raced) as lease:
            self.assertIsNone(self.take("pool"))
            lease.side_effect = None
            lease.return_value = [{"job_id": 92}]
            self.assertEqual(self.take("pool")["job_id"], 92)
        self.assertEqual(queue_wakeup.generation(), first)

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

    def test_capacity_exception_never_strands_the_pool_leader(self):
        with (patch.object(jobs, "_pool_waiters", []),
              patch.object(jobs, "pool_workers", side_effect=RuntimeError("capacity"))):
            with self.assertRaisesRegex(RuntimeError, "capacity"):
                self.take("pool")
            self.assertFalse(jobs._pool_waiters)

    def test_direct_burst_has_no_collection_delay_and_claims_only_waiting_threads(self):
        start = threading.Barrier(3, timeout=6)
        release = threading.Event()
        sizes = []

        def claim(*args, source_slots=None, **kwargs):
            sizes.append(source_slots or 1)
            if not source_slots:
                start.wait()
                self.assertTrue(release.wait(6))
                return {"job_id": threading.get_ident()}
            return [{"job_id": i} for i in range(source_slots)]

        with patch.object(jobs, "claim", side_effect=claim), ThreadPoolExecutor(10) as workers:
            try:
                first = [workers.submit(self.take, "source") for _ in range(2)]
                start.wait()
                rest = [workers.submit(self.take, "source") for _ in range(8)]
                with jobs._pending_claims:
                    self.assertTrue(jobs._pending_claims.wait_for(lambda: len(jobs._source_waiters) == 8, 4))
            finally:
                release.set()
            results = [t.result(6) for t in first + rest]
        self.assertEqual(len({r["job_id"] for r in results}), 10)
        self.assertEqual(sizes, [1, 1, 8])
        self.assertFalse(jobs._source_waiters)

    def test_batched_claim_loss_releases_one_lease_per_reader_and_does_not_replay(self):
        from contextlib import contextmanager

        from worker.database import connect

        @contextmanager
        def checkout():
            if mode == "unavailable":
                raise jobs.OperationalError("unavailable")
            with connect() as db:
                yield db
            if mode == "lost":
                raise jobs.OperationalError("commit acknowledgment lost")

        def claim(*args, source_slots=None, **kwargs):
            self.assertEqual(source_slots, 6)
            if mode == "stop":
                self.stop.set()
            return [{"job_id": i, "lease_owner": str(i)} for i in range(source_slots)]

        for mode in ("lost", "unavailable", "stop", "recovered"):
            self.stop.clear()
            with (
                self.subTest(mode=mode), patch.object(jobs, "_source_idle", None),
                patch.object(jobs, "_source_claims", threading.BoundedSemaphore(1)) as gate,
                patch.object(jobs, "connect", side_effect=checkout) as connections,
                patch.object(jobs, "claim", side_effect=claim),
                ThreadPoolExecutor(6) as workers,
            ):
                with gate:
                    tasks = [workers.submit(self.take, "source") for _ in range(6)]
                    with jobs._pending_claims:
                        self.assertTrue(jobs._pending_claims.wait_for(lambda: len(jobs._source_waiters) == 6, 4))
                ids = []
                for task in tasks:
                    if mode == "unavailable":
                        with self.assertRaisesRegex(jobs.OperationalError, "unavailable"):
                            task.result(4)
                    elif mode == "lost":
                        with self.assertRaises(jobs.InterruptedLease) as lost:
                            task.result(4)
                        ids.append(lost.exception.job["job_id"])
                    elif mode == "stop":
                        self.assertIsNone(task.result(4))
                    else:
                        ids.append(task.result(4)["job_id"])
                self.assertEqual(connections.call_count, 1)
                self.assertFalse(jobs._source_waiters)
                if mode in {"lost", "recovered"}:
                    self.assertCountEqual(ids, range(6))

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

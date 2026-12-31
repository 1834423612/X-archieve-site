"""Page writer contention uses real advisory locks on the isolated test database."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, BoundedSemaphore
from time import monotonic, sleep
from unittest import TestCase
from unittest.mock import patch

from worker import ingest, jobs, page_writes
from worker.database import connect


class WriterContention(TestCase):
    def test_identity_commit_returns_slot_before_the_listing_and_disconnects_never_pin_it(self):
        slots = BoundedSemaphore(1)
        with patch.object(page_writes, "_slots", slots), connect() as db:
            with self.assertRaisesRegex(ConnectionError, "dropped"), jobs._page_pipeline(db):
                ingest.guard(db)
                self.assertFalse(slots.acquire(False))
                jobs.checkpoint_identity(db, {"job_id": -1}, {"source": "fxembed"})
                self.assertTrue(slots.acquire(False))
                slots.release()
                ingest.guard(db)
                self.assertFalse(slots.acquire(False))
                raise ConnectionError("dropped")
            db.rollback()
            self.assertTrue(slots.acquire(False))
            slots.release()
            ingest.guard(db)
            self.assertTrue(slots.acquire(False))
            slots.release()

    def test_burst_keeps_user_edits_ahead_of_the_full_worker_backlog(self):
        width = 12
        arrivals = Barrier(width + 1)
        order = []

        def save(index):
            with connect() as db, jobs._page_pipeline(db):
                # Simulate completed independent reads. None of the readers
                # should hold writer capacity during a network operation.
                db.execute("SELECT 1").fetchone()
                arrivals.wait(8)
                ingest.guard(db)
                ingest.guard(db)
                db.execute("SELECT 1").fetchone()
                order.append(index)

        def edit():
            with connect() as db:
                ingest.guard(db)
                order.append("manual")

        with ThreadPoolExecutor(width + 1) as pool, connect() as blocker:
            ingest.guard(blocker)
            wave = [pool.submit(save, i) for i in range(width)]
            arrivals.wait(8)

            def waiting(minimum):
                until = monotonic() + 6
                while monotonic() < until:
                    count = blocker.execute("""SELECT count(*) n FROM pg_locks
                        WHERE database=(SELECT oid FROM pg_database WHERE datname=current_database())
                          AND locktype='advisory' AND classid=0 AND objid=%s AND NOT granted""",
                        (ingest.LOCK,),
                    ).fetchone()["n"]
                    if count >= minimum:
                        return count
                    sleep(.01)
                self.fail(f"Too few workers queued for the writer lock: {count}")

            try:
                waiting(4)
                user = pool.submit(edit)
                waiting(5)
            finally:
                blocker.rollback()
            user.result(10)
            for task in wave:
                task.result(10)
        self.assertLessEqual(order.index("manual"), 4)
        self.assertCountEqual(order, ["manual", *range(width)])

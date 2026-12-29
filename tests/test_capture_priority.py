"""Fresh submissions should win exactly at the next free page boundary."""

from unittest import TestCase
from unittest.mock import patch

from worker import jobs, reply_queue
from worker.database import connect
from worker.ingest import FIRST_CAPTURE, ingest_page, queue


class CapturePriority(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(
            patch.dict(
                "os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}
            )
        )

    def task(self, name, *, fresh=False):
        self.db.execute(
            "INSERT INTO targets(handle,source,state) VALUES (%s,'fxembed','syncing')",
            (name,),
        )
        queue(
            self.db,
            "timeline",
            name,
            {"handle": name, "source": "fxembed", "scope": name},
            priority=FIRST_CAPTURE if fresh else 100,
        )

    def test_new_head_before_download_or_forced_repair_on_shared_worker(self):
        queue(self.db, "download", "photo", {}, priority=5)
        queue(
            self.db,
            "status",
            "manual",
            {"id": "9", "source": "fxembed", "forceNext": "single"},
        )
        self.task("added", fresh=True)
        self.assertEqual(jobs.claim(self.db, lane="archive")["dedupe_key"], "added")
        self.assertEqual(jobs.claim(self.db, lane="archive")["dedupe_key"], "photo")

    def test_collectors_share_exclusive_first_reads_and_respect_cooldowns(self):
        for i in range(5):
            self.task("new" + str(i), fresh=True)
        self.task("old")
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')"
        )
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        batch = jobs.claim(self.db, lane="pool", pool_slots=3, prefer_articles=True)
        self.assertEqual(len(batch), 3)
        mirror = jobs.claim(self.db, lane="mirror")
        self.db.execute("DELETE FROM provider_cooldowns")
        official = jobs.claim(self.db, lane="source")
        self.assertEqual(
            {j["dedupe_key"] for j in [*batch, mirror, official]},
            {"new" + str(i) for i in range(5)},
        )

    def test_pool_profile_retains_priority_until_first_listing_checkpoint(self):
        self.task("reader", fresh=True)

        def run(rows):
            job = jobs.claim(self.db, lane="pool")
            self.assertEqual(job["dedupe_key"], "reader")
            job["_poolLease"] = True
            with (
                patch(
                    "worker.jobs.public_profile",
                    return_value={"id": "8", "screen_name": "reader", "name": "Reader"},
                ),
                patch("worker.jobs.fetch_page", return_value=(rows, "p1." + "x" * 60)),
            ):
                jobs.process_mirror(self.db, job, pool=True)
            return self.db.execute(
                "SELECT * FROM jobs WHERE dedupe_key='reader'"
            ).fetchone()

        self.assertEqual(run([])["priority"], FIRST_CAPTURE)
        saved = run(
            [{"id": "8", "author": {"id": "8", "handle": "reader"}, "text": "saved"}]
        )
        self.assertGreater(saved["priority"], FIRST_CAPTURE)
        self.assertTrue(saved["payload"]["pool"]["next"])
        self.task("next", fresh=True)
        self.assertEqual(jobs.claim(self.db, lane="pool")["dedupe_key"], "next")
        self.assertEqual(jobs.claim(self.db, lane="pool")["dedupe_key"], "reader")

    def seed(self, n):
        for i in range(n):
            uid = str(100 + i)
            name = "user" + uid
            self.db.execute(
                "INSERT INTO targets(handle,user_id,source,state) VALUES (%s,%s,'fxembed','waiting')",
                (name, uid),
            )
            ingest_page(
                self.db,
                {
                    "posts": [
                        {
                            "id": uid,
                            "author": {"id": uid, "handle": name},
                            "text": "post",
                        }
                    ]
                },
            )
            self.db.execute(
                """WITH parent AS (
                INSERT INTO jobs(job_type,dedupe_key,state,payload) VALUES ('timeline',%s,'succeeded','{}')
                RETURNING job_id)
                INSERT INTO reply_candidates(post_id,author_uid,handle,parent_job_id,reported)
                SELECT %s,%s,%s,job_id,3 FROM parent""",
                (name, uid, uid, name),
            )

    def test_pool_can_refill_after_official_and_mirror_cool_down(self):
        self.seed(8)
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
              ('fxembed',now()+interval '5 minutes'), ('fxembed_mirror',now()+interval '5 minutes')""")
        self.db.execute("""INSERT INTO public_target_holds VALUES
              ('fxembed','post:100',now()+interval '1 hour')""")
        with patch("worker.media_queue.pool_workers", return_value=6):
            reply_queue.dispatch(self.db)
        batch = jobs.claim(self.db, lane="pool", pool_slots=6)
        self.assertEqual(len(batch), 6)
        self.assertNotIn("100", {job["payload"]["id"] for job in batch})
        self.assertFalse(jobs.claim(self.db, lane="source"))
        self.assertFalse(jobs.claim(self.db, lane="mirror"))

    def test_all_providers_cooling_or_disabled_leaves_hints_unspent(self):
        self.seed(5)
        self.db.execute("""INSERT INTO provider_cooldowns VALUES
              ('fxembed',now()+interval '5 minutes'), ('fxembed_mirror',now()+interval '5 minutes'),
              ('fxembed_pool',now()+interval '10 minutes')""")
        reply_queue.dispatch(self.db)
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM reply_candidates WHERE requested>0"
            ).fetchone()
        )
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_pool'")
        with patch("worker.pool_client.enabled", return_value=False):
            reply_queue.dispatch(self.db)
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM reply_candidates WHERE requested>0"
            ).fetchone()
        )

    def test_pool_can_recover_expired_official_lease_but_not_live_work(self):
        self.task("restart", fresh=True)
        original = jobs.claim(self.db, lane="source")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute(
            "UPDATE jobs SET lease_until=now()-interval '1 second' WHERE job_id=%s",
            (original["job_id"],),
        )
        recovered = jobs.claim(self.db, lane="pool")
        self.assertEqual(recovered["job_id"], original["job_id"])
        self.assertGreater(recovered["lease_token"], original["lease_token"])
        with self.assertRaises(jobs.LostLease):
            jobs.release(self.db, original, "succeeded")

    def test_batch_honors_remaining_capacity_and_never_reserves_more_on_repeated_scans(
        self,
    ):
        self.seed(10)
        with patch.dict(
            "os.environ", ARCHIVE_REPLY_QUEUE_LIMIT="5", ARCHIVE_POOL_WORKERS="3"
        ):
            for expected in (3, 2, 0):
                dispatched = reply_queue.dispatch(self.db)
                self.assertEqual(dispatched.rowcount, expected)
        self.assertEqual(len(jobs.claim(self.db, lane="pool", pool_slots=6)), 5)

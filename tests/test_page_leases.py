"""Public single-page leases, real PostgreSQL with no network or sleeps."""

from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import jobs, provider_limit
from worker.database import connect
from worker.ingest import queue


class PageLeases(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.object(provider_limit, "connect", side_effect=lambda: nullcontext(self.db)))

    def start(self, handle="fresh"):
        queue(self.db, "timeline", handle, {"handle": handle, "source": "fxembed"})
        return jobs.claim(self.db, lane="source")

    def budget(self, job):
        return self.db.execute("""SELECT extract(epoch from lease_until-clock_timestamp()) AS secs
                                  FROM jobs WHERE job_id=%s""", (job["job_id"],)).fetchone()["secs"]

    def test_bounded_restart_and_late_response_cannot_replace_the_new_lease(self):
        old = self.start()
        self.assertLessEqual(self.budget(old), 180)
        self.assertGreater(self.budget(old), 165)
        self.db.execute("UPDATE jobs SET lease_until=now()-interval '1 second' WHERE job_id=%s", (old["job_id"],))
        current = jobs.claim(self.db, lane="source")
        self.assertEqual(current["lease_token"], old["lease_token"] + 1)
        self.assertFalse(jobs.renew(self.db, old))
        with self.assertRaises(jobs.LostLease):
            jobs.release(self.db, old, "succeeded")
        jobs.fence(self.db, current)
        self.assertTrue(jobs.renew(self.db, current))
        self.assertLessEqual(self.budget(current), 180)

    def test_long_transfer_keeps_its_original_budget(self):
        queue(self.db, "download", "download", {"profile": "8"})
        job = jobs.claim(self.db, lane="download")
        self.assertGreater(self.budget(job), 885)
        self.assertTrue(jobs.renew(self.db, job))
        self.assertGreater(self.budget(job), 885)

    def test_only_slow_pages_touch_a_lease_and_never_refresh_on_a_timer_alone(self):
        job = self.start()
        self.db.execute("UPDATE jobs SET lease_until=now()+interval '100 seconds' WHERE job_id=%s", (job["job_id"],))
        with patch("worker.job_lease.clock", return_value=(0, 0)) as clock, provider_limit.monitor(job):
            clock.return_value = (49, 49)
            provider_limit._reserve("fxembed")
            self.assertLessEqual(self.budget(job), 100)
            clock.return_value = (65, 65)
            self.assertLessEqual(self.budget(job), 100)
            provider_limit._reserve("fxembed_pool")
            self.assertGreater(self.budget(job), 165)
            self.assertLessEqual(self.budget(job), 180)
            self.db.execute("UPDATE jobs SET lease_until=now()+interval '100 seconds' WHERE job_id=%s", (job["job_id"],))
            clock.return_value = (70, 70)
            provider_limit._reserve("fxembed")
            self.assertLessEqual(self.budget(job), 100)

    def test_suspended_clock_never_revives_an_expired_claim_or_sends_another_read(self):
        job = self.start()
        with patch("worker.job_lease.clock", return_value=(5, 5)) as clock, provider_limit.monitor(job):
            self.db.execute("UPDATE jobs SET lease_until=now()-interval '1 second' WHERE job_id=%s", (job["job_id"],))
            clock.return_value = (6, 210)
            with self.assertRaises(jobs.LostLease), provider_limit.Request(False):
                self.fail("expired job reached transport")
        with provider_limit.monitor():
            self.assertIsNone(provider_limit._reserve("fxembed"))

    def test_lost_owner_during_claim_delivery_never_touches_a_new_owner_or_probe(self):
        job = self.start()
        self.db.execute("UPDATE jobs SET lease_owner='other' WHERE job_id=%s", (job["job_id"],))
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed', now()-interval '1 minute')")
        with patch("worker.job_lease.clock", return_value=(65, 65)), provider_limit.monitor(job, started=(0, 0)):
            with self.assertRaises(jobs.LostLease):
                provider_limit._reserve("fxembed")
        self.assertTrue(self.db.execute(
            "SELECT retry_at < now() AS expired FROM provider_cooldowns WHERE provider='fxembed'"
        ).fetchone()["expired"])

    def test_fast_direct_read_without_a_coordinator_spends_one_quota_checkout(self):
        with (patch.object(provider_limit.official_gate, "_path", return_value=None),
              provider_limit.monitor(self.start()), provider_limit.Request(True)):
            self.assertEqual(provider_limit.connect.call_count, 1)

    def test_remote_gate_still_revalidates_concurrent_cooldown_before_dispatch(self):
        def other_worker():
            self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '1 minute')")
            return 0

        with (patch.object(provider_limit.official_gate, "enter", side_effect=other_worker),
              provider_limit.monitor(self.start()), self.assertRaises(provider_limit.Waiting),
              provider_limit.Request(True)):
            self.fail("remote approval cannot overrule a new durable cooldown")
        self.assertEqual(provider_limit.connect.call_count, 2)

    def test_expired_leases_in_a_wave_and_late_workers_stay_fenced_individually(self):
        for i in range(8):
            name = f"person{i}"
            queue(self.db, "timeline", name, {"handle": name, "source": "fxembed"})
        first = jobs.claim(self.db, lane="source", source_slots=8)
        self.assertEqual(len(first), 8)
        for row in first:
            self.assertLessEqual(self.budget(row), 180)
        old = {row["job_id"]: row for row in first[1::2]}
        self.db.execute("UPDATE jobs SET lease_until=now()-interval '1 second' WHERE job_id=ANY(%s)", (list(old),))
        returned = jobs.claim(self.db, lane="source", source_slots=8)
        self.assertCountEqual([row["job_id"] for row in returned], old)
        for row in returned:
            with self.assertRaises(jobs.LostLease):
                jobs.fence(self.db, old[row["job_id"]])
            jobs.fence(self.db, row)
        for current in first[::2]:
            jobs.fence(self.db, current)
        self.assertFalse(jobs.claim(self.db, lane="source", source_slots=8))

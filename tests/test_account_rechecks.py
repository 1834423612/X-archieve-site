"""Only independent profile checks for the same public owner can close an account."""

from unittest import TestCase
from unittest.mock import patch

from worker import crawl, ingest, jobs, sources
from worker.database import connect
from worker.media import UpstreamError


class SuspensionRechecks(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.wire = self.enterContext(patch.object(sources, "request_json"))
        self.db.execute("""INSERT INTO targets(handle,user_id,source,state)
                         VALUES ('artist','18','fxembed','syncing')""")
        self.head = {"handle": "artist", "source": "fxembed", "userId": "18", "anchorUserId": "18"}
        ingest.queue(self.db, "timeline", "head", self.head)
        self.id = self.db.execute("""UPDATE jobs SET attempts=3, last_error_code='http_500'
                                  WHERE dedupe_key='head' RETURNING job_id""").fetchone()["job_id"]
        ingest.queue(self.db, "timeline", "sibling", {**self.head, "backlog": True})

    def target(self):
        return self.db.execute("SELECT state FROM targets WHERE handle='artist'").fetchone()["state"]

    def status(self):
        return self.db.execute("""SELECT reason FROM remote_accounts WHERE handle='artist'
                              AND user_id='18' AND resolved_at IS NULL""").fetchone()

    def suspect(self, before_commit=None):
        task = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(task)
        self.assertEqual(task["job_id"], self.id)
        self.wire.side_effect = [{"reason": "suspended", "code": 404, "id": "18"}, UpstreamError(404)]
        with self.assertRaises(sources.SourceError) as error:
            jobs.collect_page(self.db, task)
        self.assertEqual(error.exception.code, "profile_suspected")
        if before_commit:
            before_commit()
        jobs.handle_failure(self.db, task, error.exception)

    def advance(self):
        self.db.execute("""UPDATE jobs SET run_after=now(),updated_at=now()-interval '1 day'
                           WHERE job_type='timeline'""")
        jobs.schedule(self.db)

    def test_only_one_automatic_recheck_for_parked_public_head(self):
        self.suspect()
        jobs.schedule(self.db)
        self.assertIsNone(self.status())
        self.assertEqual(self.target(), "paused")
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.advance()
        self.suspect()
        self.assertEqual(self.target(), "disabled")
        self.assertEqual(self.status(), {"reason": "suspended"})
        self.assertEqual(self.wire.call_count, 4)
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertFalse(crawl.retry_job(self.db, self.id))
        self.assertFalse(self.db.execute("SELECT FROM jobs WHERE state<>'succeeded'").fetchall())
        self.assertEqual(crawl.dashboard(self.db, {"filter": "paused"})["counts"]["paused"], 0)

    def test_matching_manual_recheck_also_finishes(self):
        self.suspect()
        self.assertTrue(crawl.retry_job(self.db, self.id))
        self.suspect()
        self.assertEqual(self.status(), {"reason": "suspended"})

    def test_upgrade_rechecks_a_parked_head_but_not_its_siblings(self):
        self.db.execute("""UPDATE jobs SET state='paused',last_error_code='profile_suspected',
                        attempts=5,payload=payload||'{"reviewParked":true}'""")
        self.db.execute("UPDATE targets SET state='paused'")
        self.advance()
        self.suspect()
        self.assertEqual(self.status(), {"reason": "suspended"})

    def test_new_owner_disables_pending_check(self):
        self.suspect()
        self.db.execute("UPDATE targets SET user_id='19'")
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.status())

    def test_owner_changed_during_positive_probe_is_not_paused(self):
        self.suspect()
        self.advance()
        task = jobs.claim(self.db, lane="source")
        reported = {"reason": "suspended", "code": 404, "id": "18"}
        self.wire.side_effect = [reported, reported]
        with self.assertRaises(sources.SourceError) as error:
            jobs.collect_page(self.db, task)
        self.assertEqual(error.exception.code, "profile_suspended")
        self.db.execute("UPDATE targets SET state='waiting',user_id='19'")
        jobs.handle_failure(self.db, task, error.exception)
        self.assertEqual(self.target(), "waiting")
        self.assertIsNone(self.status())

    def test_newer_job_prevents_automatic_confirmation(self):
        self.suspect()
        ingest.queue(self.db, "timeline", "new", self.head)
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE dedupe_key='new'")
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.status())

    def test_disabled_target_while_in_flight_is_not_reactivated(self):
        self.suspect()
        self.assertTrue(crawl.retry_job(self.db, self.id))
        self.suspect(lambda: self.db.execute("UPDATE targets SET state='disabled'"))
        self.assertEqual(self.target(), "disabled")
        self.assertIsNone(self.status())

    def test_protected_target_is_not_rescheduled(self):
        self.suspect()
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('18','artist')")
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.status())

    def test_no_uid_suspension_is_inconclusive(self):
        self.suspect()
        self.assertTrue(crawl.retry_job(self.db, self.id))
        task = jobs.claim(self.db, lane="source")
        self.wire.side_effect = [{"reason": "suspended", "code": 404}]
        with self.assertRaises(sources.SourceError) as error:
            jobs.collect_page(self.db, task)
        jobs.handle_failure(self.db, task, error.exception)
        self.assertEqual(error.exception.code, "profile_unconfirmed")
        self.assertIsNone(self.status())
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_interrupted_probe_does_not_spawn_new_sweeps(self):
        self.db.execute("""UPDATE jobs SET payload=payload||'{"profileRoute":"replies"}'
                           WHERE dedupe_key='head'""")
        self.suspect()
        self.advance()
        task = jobs.claim(self.db, lane="source")
        self.wire.side_effect = [UpstreamError(503)]
        with self.assertRaises(UpstreamError) as error:
            jobs.collect_page(self.db, task)
        jobs.handle_failure(self.db, task, error.exception)
        self.assertIsNone(self.status())
        self.assertIsNone(self.db.execute("SELECT FROM jobs WHERE payload ? 'recoveryRoute'").fetchone())
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.status())

    def test_public_recheck_recovers_without_any_suspension_evidence(self):
        self.suspect()
        self.advance()
        self.wire.side_effect = [{"user": {"id": "18", "screen_name": "artist", "protected": False}}]
        with patch.object(jobs, "anchored_page", return_value=([], None, "media")):
            jobs.collect_page(self.db, jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.status())
        self.assertEqual(self.target(), "waiting")
        self.assertIsNone(self.db.execute(
            "SELECT FROM jobs WHERE payload ?| ARRAY['reviewRetried','reviewParked']"
        ).fetchone())

    def test_mismatched_profile_recheck_does_not_mark_or_repeat(self):
        self.suspect()
        self.advance()
        task = jobs.claim(self.db, lane="source")
        self.wire.side_effect = [{"reason": "suspended", "code": 404, "id": "19"}]
        with self.assertRaises(sources.SourceError) as error:
            jobs.collect_page(self.db, task)
        jobs.handle_failure(self.db, task, error.exception)
        self.assertIsNone(self.status())
        self.assertEqual(error.exception.code, "profile_mismatch")
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))

    def test_recheck_honors_provider_cooldown(self):
        self.suspect()
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.advance()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(self.status())
        self.db.execute("DELETE FROM provider_cooldowns")
        self.suspect()
        self.assertEqual(self.status(), {"reason": "suspended"})

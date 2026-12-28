"""Recheck incomplete public conversations in place with a bounded admission rate."""

from unittest import TestCase
from unittest.mock import patch

from worker import crawl, jobs
from worker.database import connect
from worker.remote_state import mark_protected


def page(pid="70", direct=("71",), total=2):
    def item(key):
        return {"id": key, "author": {"id": "7", "screen_name": "sample"}, "text": key}

    return {
        "status": {**item(pid), "replies": total},
        "replies": [{**item(key), "replying_to": {"status": pid}} for key in direct],
    }


class ReplyRecovery(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.http = self.enterContext(patch("worker.sources.request_json"))
        self.enterContext(patch.dict("os.environ", {"ARCHIVE_REPLY_QUEUE_LIMIT": "16"}))

    def job(self, pid="70"):
        return self.db.execute(
            "SELECT * FROM jobs WHERE job_type='status' AND payload->>'id'=%s ORDER BY job_id DESC LIMIT 1",
            (pid,),
        ).fetchone()

    def fetch(self, data):
        task = jobs.claim(self.db, lane="source")
        self.assertIsNotNone(task)
        self.http.return_value = data
        jobs.process(self.db, task)

    def seed(self, pid="70", direct=("71",), total=2):
        crawl.enqueue(self.db, [("status", pid)])
        self.fetch(page(pid, direct, total))
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.fetch(page(pid, direct, total))
        self.assertEqual(self.job(pid)["state"], "succeeded")
        return self.job(pid)["job_id"]

    def age(self, seconds):
        self.db.execute(
            "UPDATE jobs SET updated_at=now()-make_interval(secs=>%s) WHERE job_type='status' AND state='succeeded'",
            (seconds,),
        )

    def test_later_visible_reply_fills_only_the_gap_on_the_same_job(self):
        original = self.seed()
        self.age(60)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))
        self.age(1801)
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "ready")
        self.assertEqual(self.job()["job_id"], original)
        self.fetch(page(direct=("72",)))
        self.assertEqual(self.http.call_args.args[1]["ranking_mode"], "likes")
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertEqual(
            self.db.execute(
                "SELECT direct_reply_ids, reply_state FROM source_progress"
            ).fetchone(),
            {"direct_reply_ids": ["71", "72"], "reply_state": "endpoint_exhausted"},
        )
        self.age(100000)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))
        self.assertEqual(self.http.call_count, 3)
        self.assertEqual(
            self.db.execute("SELECT count(*) AS n FROM jobs").fetchone()["n"], 1
        )

    def recheck_page(self, key, cursor):
        self.db.execute("UPDATE jobs SET run_after=now()")
        data = page(direct=(key,) if key else (), total=3)
        self.fetch({**data, "cursor": {"bottom": cursor}})
        return self.db.execute("SELECT * FROM source_progress").fetchone()

    def test_recheck_traverses_known_pages_to_reach_new_reply_after_page_two(self):
        self.seed(direct=("71", "72"), total=3)
        self.age(1801)
        jobs.schedule(self.db)
        self.recheck_page("71", "second")
        progress = self.recheck_page("72", "third")
        self.assertEqual(progress["cursor"], "third")
        progress = self.recheck_page("73", None)
        self.assertEqual(self.http.call_args.args[1]["cursor"], "third")
        self.assertEqual(progress["direct_reply_ids"], ["71", "72", "73"])
        self.assertEqual(progress["reply_state"], "endpoint_exhausted")
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM captured_items").fetchone()["n"], 4)

    def test_recheck_stops_rotating_replays_and_restarts_traversal_on_new_ranking(self):
        self.seed(direct=("71", "72"), total=3)
        self.age(1801)
        jobs.schedule(self.db)
        self.recheck_page("71", "second")
        self.assertIsNone(self.recheck_page("71", "rotating")["cursor"])
        self.assertEqual(self.job()["payload"]["ranking"], "recency")
        self.recheck_page("72", "second")
        self.assertEqual(self.recheck_page("71", "third")["cursor"], "third")
        self.assertIsNone(self.recheck_page(None, "empty")["cursor"])
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertEqual(self.http.call_count, 7)

    def test_known_thread_alone_or_repeated_cursor_never_extends_a_recheck(self):
        self.seed(direct=("71", "72"), total=3)
        self.age(1801)
        jobs.schedule(self.db)
        self.recheck_page("71", "second")
        self.assertIsNone(self.recheck_page("72", "second")["cursor"])
        self.assertEqual(self.job()["payload"]["ranking"], "recency")
        self.recheck_page("71", "second")
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.fetch({
            **page(direct=(), total=3),
            "thread": page(direct=("72",))["replies"],
            "cursor": {"bottom": "thread-only"},
        })
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertEqual(
            self.db.execute("SELECT cursor, direct_reply_ids FROM source_progress").fetchone(),
            {"cursor": None, "direct_reply_ids": ["71", "72"]},
        )

    def test_status_only_without_a_count_gets_a_later_conversation_check(self):
        crawl.enqueue(self.db, [("status", "70")])
        self.fetch({"status": page(total=None)["status"]})
        self.age(1805)
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "ready")
        self.fetch(page(direct=("72",), total=1))
        self.assertEqual(
            self.db.execute(
                "SELECT direct_reply_ids,reply_state FROM source_progress"
            ).fetchone(),
            {"direct_reply_ids": ["72"], "reply_state": "endpoint_exhausted"},
        )

    def test_old_partial_snapshots_and_private_targets_do_not_reopen(self):
        self.seed()
        self.age(6000)
        crawl.enqueue(self.db, [("status", "70")], refresh=True)
        self.fetch(page(direct=("71", "72")))
        self.age(6000)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))
        self.seed("80", ("81",))
        self.age(6000)
        mark_protected(self.db, "7", "sample")
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))

    def test_only_one_recheck_in_flight_and_pauses_or_rate_limits_win(self):
        self.seed()
        self.seed("80", ("81",))
        self.age(6000)
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '5 minutes')"
        )
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "succeeded")
        self.db.execute("DELETE FROM provider_cooldowns")
        jobs.schedule(self.db)
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "ready")
        self.assertEqual(self.job("80")["state"], "succeeded")
        self.assertTrue(crawl.pause_job(self.db, self.job()["job_id"]))
        jobs.schedule(self.db)
        self.assertEqual(self.job()["last_error_code"], "manual_pause")
        self.assertEqual(self.job("80")["state"], "ready")

    def test_manual_recheck_revalidates_privacy_before_io_and_commit(self):
        self.seed()
        self.age(6000)
        jobs.schedule(self.db)
        self.http.reset_mock()
        mark_protected(self.db, "7", "sample")
        self.fetch(page(direct=("72",)))
        self.http.assert_not_called()
        self.assertEqual(self.job()["last_error_code"], "reply_scope_changed")

    def recheck_time(self):
        row, = crawl.dashboard(self.db, {"filter": "partial"})["jobs"]
        return row["recheckAfter"]

    def test_expired_provider_pause_allows_a_lone_recheck_to_probe(self):
        self.seed()
        self.age(1801)
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()-interval '1 second')")
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "ready")
        self.assertEqual(self.job()["payload"]["replyRechecks"], 1)
        self.assertIsNotNone(self.db.execute("SELECT FROM provider_cooldowns").fetchone())

    def test_independent_recheck_uses_the_ready_host_and_respects_the_owner_hold(self):
        self.seed()
        self.age(1801)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}))
        self.db.execute("INSERT INTO provider_cooldowns VALUES('fxembed',now()+interval '2 hours')")
        self.db.execute("""INSERT INTO public_target_holds(provider,target,retry_at)
                           VALUES ('fxembed','uid:7',now()+interval '1 hour')""")
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "succeeded")
        self.db.execute("DELETE FROM public_target_holds")
        blocked = self.db.execute("""INSERT INTO provider_cooldowns
                           VALUES('fxembed_mirror',now()+interval '5 minutes') RETURNING retry_at""").fetchone()
        self.assertEqual(self.recheck_time(), blocked["retry_at"].isoformat())
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "succeeded")
        self.db.execute("DELETE FROM provider_cooldowns WHERE provider='fxembed_mirror'")
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        task = jobs.claim(self.db, lane="mirror")
        self.assertIsNotNone(task)
        self.http.return_value = page(direct=("72",))
        jobs.process(self.db, task)
        self.assertEqual(self.http.call_args.args[0], "https://mirror.example.org/2/conversation/70")
        self.assertEqual(self.job()["state"], "succeeded")

    def test_dashboard_never_promises_a_recheck_before_provider_pause_ends(self):
        self.seed()
        self.age(1801)
        pause = self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour') RETURNING retry_at"
        ).fetchone()["retry_at"]
        self.assertEqual(self.recheck_time(), pause.isoformat())
        jobs.schedule(self.db)
        self.assertEqual(self.job()["state"], "succeeded")

    def test_dashboard_suppresses_recheck_without_queue_or_public_access(self):
        self.seed()
        self.assertIsNotNone(self.recheck_time())
        with patch.dict("os.environ", {"ARCHIVE_REPLY_QUEUE_LIMIT": "0"}):
            self.assertIsNone(self.recheck_time())
        mark_protected(self.db, "7", "sample")
        self.assertIsNone(self.recheck_time())
        self.age(1801)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))

    def test_dashboard_has_no_recheck_when_an_older_snapshot_already_covers_count(self):
        crawl.enqueue(self.db, [("status", "70")])
        self.fetch(page(direct=("71", "72")))
        crawl.enqueue(self.db, [("status", "70")], refresh=True)
        self.fetch(page())
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.fetch(page())
        self.assertIsNone(self.recheck_time())
        self.age(1801)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))

    def test_recheck_does_not_commit_a_result_after_the_target_becomes_protected(self):
        self.seed()
        self.age(6000)
        jobs.schedule(self.db)

        def changed(*args, **kwargs):
            mark_protected(self.db, "7", "sample")
            return page(direct=("72",))

        self.http.side_effect = changed
        self.fetch(page())
        self.assertEqual(self.job()["last_error_code"], "reply_scope_changed")
        self.assertIsNone(
            self.db.execute("SELECT FROM posts WHERE post_id='72'").fetchone()
        )

    def test_no_change_rechecks_slow_down_then_stop(self):
        self.seed()
        for delay in (1800, 21600, 86400):
            self.age(delay - 5)
            jobs.schedule(self.db)
            self.assertEqual(self.job()["state"], "succeeded")
            self.age(delay + 1)
            jobs.schedule(self.db)
            self.assertEqual(self.job()["state"], "ready")
            self.fetch(page())
            self.db.execute("UPDATE jobs SET run_after=now()")
            self.fetch(page())
        self.age(500000)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))
        self.assertEqual(self.http.call_count, 8)
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed',now()+interval '1 hour')")
        self.assertIsNone(self.recheck_time())
        self.assertEqual(
            self.db.execute("SELECT reply_state FROM source_progress").fetchone()[
                "reply_state"
            ],
            "partial",
        )

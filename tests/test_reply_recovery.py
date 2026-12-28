"""Finish a public conversation without retrying invisible reply counts."""

from pathlib import Path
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
        self.assertEqual(self.job(pid)["state"], "succeeded")
        return self.job(pid)["job_id"]

    def age(self, seconds):
        self.db.execute(
            "UPDATE jobs SET updated_at=now()-make_interval(secs=>%s) WHERE job_type='status' AND state='succeeded'",
            (seconds,),
        )

    def test_closed_gap_remains_done_across_all_former_retry_windows(self):
        original = self.seed()
        for wait in (60, 1801, 21601, 86401, 500000):
            self.age(wait)
            jobs.schedule(self.db)
            jobs.schedule(self.db)
            self.assertIsNone(jobs.claim(self.db))
        self.assertEqual(self.job()["job_id"], original)
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertEqual(self.http.call_count, 1)
        self.assertNotIn("replyRechecks", self.job()["payload"])
        self.assertFalse(crawl.dashboard(self.db, {"filter": "partial"})["jobs"])
        (row,) = crawl.dashboard(self.db, {"filter": "done"})["jobs"]
        self.assertEqual(row["replyState"], "visible_only")
        self.assertIsNone(row["recheckAfter"])
        self.assertFalse(row["needsCoverage"])
        self.assertEqual((row["reportedReplies"], row["directReplyCount"]), (2, 1))

    def test_a_manual_refresh_still_reads_a_new_snapshot_and_preserves_history(self):
        original = self.seed()
        self.age(6000)
        self.assertEqual(crawl.enqueue(self.db, [("status", "70")])["duplicates"], 1)
        self.assertEqual(crawl.enqueue(self.db, [("status", "70")], refresh=True)["queued"], 1)
        self.fetch(page(direct=("71", "72")))
        self.assertNotEqual(self.job()["job_id"], original)
        self.assertEqual(
            self.db.execute(
                "SELECT direct_reply_ids,reply_state FROM source_progress ORDER BY direct_reply_count"
            ).fetchall(),
            [
                {"direct_reply_ids": ["71"], "reply_state": "visible_only"},
                {"direct_reply_ids": ["71", "72"], "reply_state": "endpoint_exhausted"},
            ],
        )
        self.age(100000)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))
        self.assertEqual(self.http.call_count, 2)

    def test_explicit_refresh_still_checks_permissions_before_request(self):
        self.seed()
        crawl.enqueue(self.db, [("status", "70")], refresh=True)
        mark_protected(self.db, "7", "sample")
        self.http.reset_mock()
        self.fetch(page(direct=("72",)))
        self.http.assert_not_called()
        self.assertEqual(self.job()["state"], "paused")

    def test_explicit_refresh_still_checks_permissions_before_commit(self):
        self.seed()
        crawl.enqueue(self.db, [("status", "70")], refresh=True)

        def changed(*args, **kwargs):
            mark_protected(self.db, "7", "sample")
            return page(direct=("72",))

        self.http.side_effect = changed
        self.fetch(page())
        self.assertEqual(self.job()["state"], "paused")
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id='72'").fetchone())

    def test_cooldowns_and_budget_reset_do_not_resurrect_gaps(self):
        self.seed()
        self.age(6000)
        self.enterContext(patch.dict("os.environ", {"FXEMBED_SECONDARY_ORIGIN": "https://mirror.example.org"}))
        self.db.execute("INSERT INTO provider_cooldowns VALUES ('fxembed', now()+interval '1 hour')")
        self.db.execute("""INSERT INTO public_target_holds(provider,target,retry_at)
                           VALUES('fxembed','uid:7',now()+interval '1 hour')""")
        with patch.dict("os.environ", {"ARCHIVE_REPLY_QUEUE_LIMIT": "0"}):
            jobs.schedule(self.db)
        self.db.execute("DELETE FROM public_target_holds")
        jobs.schedule(self.db)
        self.db.execute("UPDATE provider_cooldowns SET retry_at=now()-interval '1 hour'")
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        self.assertIsNone(jobs.claim(self.db, lane="mirror"))
        self.assertEqual(self.job()["state"], "succeeded")

    def test_status_only_without_a_count_does_not_schedule_a_guess(self):
        crawl.enqueue(self.db, [("status", "70")])
        self.fetch({"status": page(total=None)["status"]})
        self.age(100000)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))
        (row,) = crawl.dashboard(self.db, {"filter": "done"})["jobs"]
        self.assertEqual(row["replyState"], "visible_only")
        self.assertIsNone(row["reportedReplies"])
        self.assertIsNone(row["recheckAfter"])

    def test_upgrade_only_relabels_completed_conversations_and_keeps_their_history(self):
        for pid in ("70", "80", "90", "100", "110", "120", "130"):
            self.seed(pid)
        self.db.execute("UPDATE source_progress SET reply_state='partial'")
        self.db.execute("UPDATE source_progress SET cursor='keep' WHERE target='80'")
        self.db.execute("UPDATE source_progress SET state='http_500' WHERE target='90'")
        self.db.execute("UPDATE jobs SET state='paused' WHERE payload->>'id'='100'")
        self.db.execute("UPDATE jobs SET state='ready' WHERE payload->>'id'='110'")
        self.db.execute("UPDATE post_versions SET is_text_complete=false WHERE post_id='120'")
        self.db.execute("UPDATE source_progress SET reply_state='status_only' WHERE target='130'")

        def history():
            return self.db.execute("""SELECT target,updated_at,reported_replies,direct_reply_ids,reply_ids,seen,cursor
                                    FROM source_progress ORDER BY target""").fetchall()

        prior = history()
        migration = Path("db/060_visible_replies.sql").read_text()
        self.db.execute(migration)
        self.db.execute(migration)
        self.assertEqual(prior, history())
        self.assertEqual(
            {r["target"] for r in self.db.execute("SELECT target FROM source_progress WHERE reply_state='visible_only'")},
            {"70", "130"},
        )

    def test_real_pool_continuation_can_upgrade_an_incomplete_post_and_queue_media(self):
        crawl.enqueue(self.db, [("status", "70")])
        with (
            patch("worker.pool_client.enabled", return_value=True),
            patch("worker.pool_client._headers", return_value={"Authorization": "simulated"}),
        ):
            first = jobs.claim(self.db, lane="pool")
            first["_poolLease"] = True
            self.http.return_value = {**page(), "truncated": True}
            with jobs.pool_scope(first):
                jobs.process(self.db, first)
        self.assertEqual(self.job()["state"], "ready")
        self.assertFalse(self.db.execute(
            "SELECT is_text_complete FROM post_versions WHERE post_id='70'"
        ).fetchone()["is_text_complete"])
        self.db.execute("UPDATE jobs SET run_after=now()")
        body = page()
        body["status"].update(text="complete", media={"all": [
            {"type": "photo", "url": "https://pbs.twimg.com/media/fixture.jpg"}
        ]})
        self.fetch(body)
        self.assertEqual(self.db.execute("""
            SELECT full_text,is_text_complete FROM posts JOIN post_versions ON version_id=selected_version_id
            WHERE posts.post_id='70'
        """).fetchone(), {"full_text": "complete", "is_text_complete": True})
        self.assertIsNotNone(self.db.execute(
            "SELECT FROM jobs WHERE job_type='download' AND payload->>'post'='70'"
        ).fetchone())

    def test_legacy_recheck_still_revalidates_the_original_owner(self):
        self.seed()
        self.db.execute("""UPDATE jobs SET state='ready', run_after=now(), payload=payload ||
                         '{"replyRechecks":1,"replyOwnerId":"7"}'::jsonb""")
        mark_protected(self.db, "7", "sample")
        self.http.reset_mock()
        self.fetch(page(direct=("72",)))
        self.http.assert_not_called()
        self.assertEqual(self.job()["last_error_code"], "reply_scope_changed")

    def test_legacy_traversal_finishes_a_valid_cursor_without_creating_another_pass(self):
        self.seed(direct=("71", "72"), total=4)
        self.db.execute("""UPDATE jobs SET state='ready', run_after=now(), payload=payload ||
                         '{"replyRechecks":1,"replyOwnerId":"7"}'::jsonb""")
        for key, token in (("71", "second"), ("72", "third"), ("73", None)):
            self.db.execute("UPDATE jobs SET run_after=now()")
            self.fetch({**page(direct=(key,), total=4), "cursor": {"bottom": token}})
        self.assertEqual(self.http.call_args.args[1]["cursor"], "third")
        progress = self.db.execute("SELECT * FROM source_progress").fetchone()
        self.assertEqual(progress["direct_reply_ids"], ["71", "72", "73"])
        self.assertEqual(progress["reply_state"], "visible_only")
        self.assertEqual(self.job()["state"], "succeeded")
        self.age(100000)
        jobs.schedule(self.db)
        self.assertIsNone(jobs.claim(self.db))

    def test_repeated_reply_page_with_rotating_cursor_finishes_once(self):
        crawl.enqueue(self.db, [("status", "70")])
        for cursor in ("one", "two"):
            self.db.execute("UPDATE jobs SET run_after=now()")
            self.fetch({**page(), "cursor": {"bottom": cursor}})
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertNotIn("ranking", self.job()["payload"])
        self.assertEqual(self.http.call_count, 2)
        self.assertEqual(self.db.execute("SELECT reply_state,cursor FROM source_progress").fetchone(),
                         {"reply_state": "visible_only", "cursor": None})

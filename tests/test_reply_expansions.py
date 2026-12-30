"""Sealed public expansions are optional background work, not new root jobs."""

import unittest
from unittest.mock import patch

from worker import jobs, pool_client
from worker.database import connect
from worker.ingest import FIRST_CAPTURE, exclude, queue
from worker.media import UpstreamError
from worker.reader import detail

ROOT = {"id": "10", "author": {"id": "9", "screen_name": "folio"}, "text": "root"}


def hint(key="a", kind="probable_spam"):
    return {"kind": kind, "id": key * 64, "poolPage": "p1." + key * 60}


def reply(pid="11", parent="10", **fields):
    return {**ROOT, "id": pid, "replying_to_status": parent, **fields}


class Expansions(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.pool_client.enabled", return_value=True))
        self.enterContext(
            patch("worker.pool_client._headers", return_value={"Authorization": "test"})
        )
        self.request = self.enterContext(patch("worker.sources.request_json"))
        queue(
            self.db,
            "status",
            "original",
            {"source": "fxembed", "id": "10", "scope": "original"},
        )

    def take(self):
        job = jobs.claim(self.db, lane="pool")
        self.assertTrue(job)
        job["_poolLease"] = True
        return job

    def run_page(self, job, replies, branches=(), **fields):
        self.request.return_value = {
            "status": {**ROOT, "replies": 70},
            "replies": list(replies),
            "replyBranches": list(branches),
            **fields,
        }
        with jobs.pool_scope(job):
            jobs.process(self.db, job)
        return self.request.call_args[0][1]

    def progress(self):
        return self.db.execute(
            "SELECT * FROM source_progress WHERE scope='original:fxembed'"
        ).fetchone()

    def test_main_has_priority_and_scope_is_never_handed_to_official(self):
        self.run_page(
            self.take(),
            [reply()],
            [hint(), hint(), {"poolPage": "raw"}],
            poolPage=hint("e")["poolPage"],
        )
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("UPDATE jobs SET run_after=now()")
        self.assertEqual(
            self.run_page(self.take(), [reply("12")])["pool_page"],
            hint("e")["poolPage"],
        )
        before = self.progress()
        self.assertIsNone(jobs.claim(self.db, lane="source"))
        queue(
            self.db,
            "status",
            "new",
            {"source": "fxembed", "id": "70"},
            priority=FIRST_CAPTURE,
        )
        urgent = self.take()
        self.assertEqual(urgent["payload"]["id"], "70")
        jobs.release(self.db, urgent, "succeeded")
        branch = self.take()
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        params = self.run_page(
            branch,
            [
                reply(
                    "13",
                    "11",
                    reply_visibility="probable_spam",
                    reply_visibility_source="prompt",
                ),
                reply("11"),
                reply("77", "55"),
            ],
            [hint(), hint("b", "more_replies")],
        )
        self.assertEqual(
            params, {"pool_page": hint()["poolPage"], "ranking_mode": "likes"}
        )
        self.assertEqual(
            self.request.call_args[0][0], pool_client.ORIGIN + "/2/conversation/10"
        )
        self.run_page(self.take(), [reply("14", "13")], [hint()])
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        progress = self.progress()
        self.assertEqual(progress["reply_ids"], ["11", "12", "13", "14"])
        self.assertEqual(progress["direct_reply_ids"], ["11", "12"])
        for k in ("cursor", "endpoint", "pages", "seen", "state"):
            self.assertEqual(progress[k], before[k], k)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM captured_items WHERE post_id='11'"
            ).fetchone()["n"],
            1,
        )
        self.assertFalse(
            self.db.execute("SELECT 1 FROM posts WHERE post_id='77'").fetchone()
        )
        self.assertIsNone(
            self.db.execute(
                "SELECT FROM reply_expansions WHERE ticket IS NOT NULL"
            ).fetchone()
        )
        self.assertNotIn(hint()["poolPage"], str(progress))
        self.assertNotIn(
            hint()["poolPage"], str(self.db.execute("SELECT * FROM jobs").fetchall())
        )
        self.assertEqual(detail(self.db, "10")["foldedReplyCount"], 2)

    def test_no_flat_relabel_by_word_or_low_engagement_or_unrelated_content(self):
        self.run_page(
            self.take(),
            [
                reply(text="Show probable spam", is_spam=False, likes=0),
                reply("12", is_probable_spam=True),
                reply("13", "12"),
                reply("14", "55", is_spam=True),
            ],
            [hint()],
        )
        self.assertEqual([p["id"] for p in detail(self.db, "10")["replies"]], ["11"])
        self.run_page(self.take(), [reply(reply_visibility="probable_spam")])
        page = detail(self.db, "10")
        self.assertEqual(page["replies"], [])
        self.assertEqual(page["foldedReplyCount"], 3)
        rows = detail(self.db, "10", reply_cursor=page["foldedReplyCursor"])["replies"]
        self.assertEqual(
            {p["id"] for p in rows if p.get("replyVisibility") == "probable_spam"},
            {"11", "12"},
        )
        self.assertEqual(self.progress()["reply_count"], 3)
        exclude(self.db, "12")
        self.assertEqual(detail(self.db, "10")["foldedReplyCount"], 1)

    def test_official_labels_are_saved_but_it_cannot_inject_a_pool_ticket(self):
        self.request.return_value = {
            "status": ROOT,
            "replies": [reply(is_spam=True)],
            "replyBranches": [hint()],
        }
        jobs.process(self.db, jobs.claim(self.db, lane="source"))
        self.assertEqual(detail(self.db, "10")["foldedReplyCount"], 1)
        self.assertIsNone(jobs.claim(self.db, lane="pool"))

    def test_recheck_comment_permission_before_io_and_commit(self):
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source,state) VALUES ('folio','9','fxembed','waiting')"
        )
        self.run_page(self.take(), [reply()], [hint(), hint("b")])

        def disable(*_args, **_kw):
            self.db.execute(
                """UPDATE targets SET capture_policy='{"comments":false}'"""
            )
            return {"status": ROOT, "replies": [reply("21")]}

        self.request.side_effect = disable
        jobs.process(self.db, self.take())
        self.assertFalse(
            self.db.execute("SELECT 1 FROM posts WHERE post_id='21'").fetchone()
        )
        job = jobs.claim(self.db, lane="pool")
        if job:
            jobs.process(self.db, job)
        self.assertEqual(self.request.call_count, 2)

    def test_cooling_refusal_expiry_and_lost_lease_leave_main_job_alone(self):
        self.run_page(self.take(), [reply()], [hint(), hint("b"), hint("c")])
        self.db.execute(
            "INSERT INTO provider_cooldowns VALUES ('fxembed_pool:conversation',now()+interval '30 s')"
        )
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.db.execute("DELETE FROM provider_cooldowns")
        original = self.take()
        self.db.execute(
            "UPDATE reply_expansions SET lease_until=now()-interval '1 second'"
        )
        renewed = self.take()
        self.assertEqual(renewed["_replyBranch"], original["_replyBranch"])
        jobs.handle_failure(self.db, original, UpstreamError(403))
        self.run_page(renewed, [reply("51")])
        jobs.handle_failure(self.db, self.take(), UpstreamError(403))
        self.db.execute("UPDATE reply_expansions SET expires_at=now()-interval '1 s'")
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM jobs WHERE dedupe_key='original' AND state='succeeded'"
            ).fetchone()
        )
        self.assertEqual(self.progress()["reply_ids"], ["11", "51"])

    def test_access_denial_never_retries_even_with_retry_after(self):
        self.run_page(self.take(), [reply()], [hint(), hint("b"), hint("c")])
        for code, delay in [(403, 20), (404, 0), (410, 5)]:
            jobs.handle_failure(
                self.db, self.take(), UpstreamError(code, retry_after=delay)
            )
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM reply_expansions WHERE ticket IS NOT NULL"
            ).fetchone()["n"],
            0,
        )

    def test_retry_once_and_stop_leased_crash_loop(self):
        self.run_page(self.take(), [reply()], [hint(), hint("b")])
        lost = self.take()
        for _ in range(2):
            self.db.execute(
                "UPDATE reply_expansions SET lease_until=now()-interval '1 s' WHERE lease_until IS NOT NULL"
            )
            job = self.take()
        self.assertNotEqual(lost["_replyBranch"], job["_replyBranch"])
        for _ in range(2):
            jobs.handle_failure(self.db, job, UpstreamError(502))
            self.db.execute("UPDATE reply_expansions SET run_after=now()")
            job = jobs.claim(self.db, lane="pool")
        self.assertIsNone(job)

    def test_empty_pages_cannot_create_infinite_nested_work(self):
        self.run_page(self.take(), [reply()], [hint()])
        self.run_page(self.take(), [], [hint("f")])
        self.assertIsNone(jobs.claim(self.db, lane="pool"))
        self.assertEqual(self.request.call_count, 2)

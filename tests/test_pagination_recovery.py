import unittest
from unittest.mock import patch

from worker.database import connect
from worker.ingest import queue
from worker.jobs import claim, handle_failure, process, schedule
from worker.media import UpstreamError
from worker.sources import SourceError, resolve_anchor


def post(pid, **fields):
    return {"id": pid, "author": {"id": "9", "screen_name": "sample"}, "text": pid, **fields}


def page(*ids, cursor=None):
    return {"results": [post(pid) for pid in ids], "cursor": {"bottom": cursor}}


class PaginationRecovery(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.http = self.enterContext(patch("worker.sources.request_json"))
        self.db.execute("INSERT INTO targets(handle,user_id,source) VALUES ('sample','9','fxembed')")
        schedule(self.db)
        self.main = self.db.execute("SELECT job_id FROM jobs").fetchone()["job_id"]

    def job(self, jid=None):
        return self.db.execute("SELECT * FROM jobs WHERE job_id=%s", (jid or self.main,)).fetchone()

    def target(self):
        return self.db.execute("SELECT * FROM targets WHERE handle='sample'").fetchone()

    def progress(self):
        return self.db.execute(
            "SELECT * FROM source_progress WHERE scope=%s",
            (self.job()["payload"]["scope"] + ":fxembed",),
        ).fetchone()

    def recoveries(self):
        return self.db.execute(
            "SELECT * FROM jobs WHERE payload ? 'recoveryRoute' ORDER BY job_id"
        ).fetchall()

    def take(self, jid=None):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_id=%s", (jid or self.main,))
        job = claim(self.db, lane="source")
        self.assertIsNotNone(job)
        self.assertEqual(job["job_id"], jid or self.main)
        return job

    def read(self, response, jid=None):
        self.http.side_effect = [response]
        process(self.db, self.take(jid))
        return self.http.call_args.args

    def test_cycle_keeps_last_good_cursor_and_starts_independent_sweeps_and_head_sync(self):
        self.read(page("20", cursor="a"))
        self.read(page("19", cursor="b"))
        self.read(page("18", cursor="a"))
        self.assertEqual(self.progress()["cursor"], "b")
        self.assertEqual(self.progress()["state"], "repeated_cursor")
        self.assertEqual(self.job()["state"], "ready")
        self.assertTrue(self.job()["payload"]["backlog"])
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(self.target()["last_success"])
        ordinary, media = self.recoveries()
        for child, endpoint in [(ordinary, "statuses"), (media, "media")]:
            url, params, _ = self.read(page("16"), child["job_id"])
            self.assertTrue(url.endswith("/" + endpoint))
            self.assertIsNone(params["cursor"])
            self.assertNotIn("with_replies", params)
        self.assertEqual(self.target()["head_ids"], ["20"])
        self.assertIsNone(self.target()["last_success"])
        self.assertEqual(self.read(page("18", cursor="a"))[1]["cursor"], "b")
        self.assertEqual(len(self.recoveries()), 2)
        self.assertEqual(self.job()["state"], "paused")
        self.db.execute("UPDATE targets SET next_sync=now()")
        schedule(self.db)
        follow = claim(self.db)
        self.assertTrue(follow["payload"]["recent"])
        self.assertEqual(follow["payload"]["headRoute"], "replies")
        self.assertEqual(follow["payload"]["anchors"], ["20"])
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 4)

    def test_duplicate_page_with_rotating_cursor_is_bounded_across_jobs(self):
        self.read(page("20", "19", cursor="a"))
        self.read(page("19", "20", cursor="b"))
        self.assertEqual(self.progress()["state"], "repeated_page")
        self.assertEqual(self.progress()["cursor"], "a")
        self.assertEqual(len(self.recoveries()), 2)
        for child in self.recoveries():
            jid = child["job_id"]
            self.read(page("18", cursor="x"), jid)
            self.read(page("18", cursor="y"), jid)
            self.assertEqual(self.job(jid)["state"], "paused")
        self.assertEqual(len(self.recoveries()), 2)

    def test_transient_failure_resumes_same_cursor_without_paid_fallback_or_duplicate_sweeps(self):
        self.read(page("20", cursor="a"))
        with patch.dict(
            "os.environ", {"TWITTERAPI_IO_KEY": "mock", "ARCHIVE_ENABLE_PAID_FALLBACK": "1"}
        ):
            for attempt in range(1, 4):
                handle_failure(self.db, self.take(), UpstreamError(500))
                self.assertEqual(self.job()["last_error_code"], "http_500")
                self.assertEqual(self.job()["payload"]["source"], "fxembed")
                self.assertEqual(self.progress()["cursor"], "a")
                self.assertEqual(len(self.recoveries()), 0 if attempt == 1 else 2)
        self.db.execute(
            "UPDATE jobs SET run_after=now()+interval '1 hour' WHERE payload ? 'recoveryRoute'"
        )
        url, params, _ = self.read(page("19"))
        self.assertEqual(params["cursor"], "a")
        self.assertEqual(params["with_replies"], "true")
        self.assertTrue(url.endswith("/id:9/statuses"))
        self.assertEqual(self.job()["state"], "succeeded")

    def test_repeated_500_detaches_checkpoint_without_marking_success_or_blocking_other_targets(self):
        self.read(page("20", cursor="a"))
        self.db.execute("UPDATE jobs SET attempts=max_attempts-1")
        handle_failure(self.db, self.take(), UpstreamError(500))
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(self.target()["last_success"])
        self.assertEqual(self.progress()["cursor"], "a")
        self.assertEqual(self.progress()["state"], "partial_scan")
        self.assertEqual(self.job()["last_error_code"], "http_500")
        self.assertTrue(self.job()["payload"]["backlog"])
        self.assertEqual(len(self.recoveries()), 2)

    def test_retry_after_and_access_errors_never_start_supplements(self):
        self.read(page("20", cursor="a"))
        self.db.execute("UPDATE jobs SET attempts=2")
        handle_failure(self.db, self.take(), UpstreamError(503, 321))
        self.assertFalse(self.recoveries())
        self.assertTrue(
            self.db.execute(
                "SELECT 1 FROM provider_cooldowns WHERE retry_at>=now()+interval '321 seconds'"
            ).fetchone()
        )
        self.db.execute("DELETE FROM provider_cooldowns")
        handle_failure(self.db, self.take(), UpstreamError(403))
        self.assertEqual(self.job()["state"], "paused")
        self.assertFalse(self.recoveries())
        self.assertEqual(self.progress()["cursor"], "a")

    def test_old_paused_automated_stalls_recover_once_without_waking_manual_or_dead_jobs(self):
        self.read(page("20", cursor="a"))
        self.db.execute("UPDATE targets SET state='paused'")
        self.db.execute(
            "UPDATE jobs SET state='paused',last_error_code='repeated_cursor',run_after=now()"
        )
        for name, reason, state in [
            ("manual", "manual_pause", "paused"),
            ("dead", "SourceError", "dead_letter"),
            ("unverified", "SourceError", "paused"),
            ("limited", "http_429", "paused"),
            ("budget", "page_budget", "paused"),
        ]:
            self.db.execute(
                "INSERT INTO targets(handle,source,state) VALUES (%s,'fxembed',%s)", (name, state)
            )
            queue(self.db, "timeline", name, {"source": "fxembed", "handle": name, "scope": name})
            self.db.execute(
                "UPDATE jobs SET state=%s,last_error_code=%s WHERE dedupe_key=%s", (state, reason, name)
            )
        schedule(self.db)
        self.assertEqual(
            {r["payload"]["handle"] for r in self.db.execute("SELECT * FROM jobs WHERE state='ready'")},
            {"sample", "unverified", "budget"},
        )
        self.assertEqual(self.progress()["cursor"], "a")
        self.db.execute(
            "UPDATE jobs SET state='paused',last_error_code='SourceError' WHERE dedupe_key='unverified'"
        )
        self.db.execute("UPDATE targets SET state='paused' WHERE handle='unverified'")
        schedule(self.db)
        self.assertEqual(
            self.db.execute("SELECT state FROM jobs WHERE dedupe_key='unverified'").fetchone()["state"],
            "paused",
        )

    def test_anchor_is_preserved_before_profile_routes_fail(self):
        self.db.execute("UPDATE targets SET user_id=NULL")
        self.db.execute("""UPDATE jobs SET payload=payload||'{"anchorPostId":"21"}'::jsonb""")
        job = self.take()
        self.http.side_effect = [
            {"status": post("21")},
            UpstreamError(500),
            UpstreamError(500),
            UpstreamError(500),
        ]
        with patch.object(self.db, "commit") as commit, self.assertRaises(UpstreamError) as caught:
            process(self.db, job, early_profile=True)
        commit.assert_called_once()
        handle_failure(self.db, job, caught.exception)
        self.assertEqual(self.job()["payload"]["anchorUserId"], "9")
        self.assertEqual(self.target()["user_id"], "9")
        self.assertIsNotNone(
            self.db.execute("SELECT FROM posts WHERE post_id='21' AND NOT is_stub").fetchone()
        )
        self.assertTrue(self.read(page("20"))[0].endswith("/id:9/statuses"))

    def test_profile_404_can_still_find_verified_public_posts_without_replies(self):
        self.db.execute("UPDATE targets SET user_id=NULL")
        self.http.side_effect = [UpstreamError(404), UpstreamError(500), page("20", cursor="older")]
        process(self.db, self.take())
        self.assertEqual(self.target()["user_id"], "9")
        self.assertEqual(self.job()["payload"]["profileRoute"], "statuses")
        url, params, _ = self.read(page("19"))
        self.assertTrue(url.endswith("/sample/statuses"))
        self.assertEqual(params["cursor"], "older")
        self.assertNotIn("with_replies", params)

    def test_wrong_anchor_pauses_without_falling_back(self):
        self.http.return_value = {"status": post("21")}
        with self.assertRaises(SourceError) as wrong:
            resolve_anchor("other", "21")
        handle_failure(self.db, self.take(), wrong.exception)
        self.assertEqual(self.job()["last_error_code"], "anchor_mismatch")
        self.assertEqual(self.job()["state"], "paused")

    def test_media_only_scan_schedules_an_independent_article_supplement(self):
        self.http.side_effect = [UpstreamError(500), UpstreamError(500), page("19")]
        process(self.db, self.take())
        self.assertEqual(self.progress()["state"], "media_only")
        children = self.recoveries()
        self.assertEqual([c["payload"]["recoveryRoute"] for c in children], ["articles"])
        child = children[0]
        self.assertGreater(child["priority"], self.job()["priority"])
        url, params, _ = self.read(page("18", cursor="article-cursor"), child["job_id"])
        self.assertTrue(url.endswith("/articles"))
        self.assertIsNone(params["cursor"])
        self.assertEqual(self.read(page("17"), child["job_id"])[1]["cursor"], "article-cursor")
        self.assertEqual(self.target()["head_ids"], ["19"])
        self.assertEqual(self.progress()["state"], "media_only")
        self.assertEqual(self.job(child["job_id"])["state"], "succeeded")

    def test_media_only_rescans_always_try_replies_and_recovery_crosses_media_head(self):
        for _ in range(2):
            self.http.reset_mock()
            self.http.side_effect = [UpstreamError(500), UpstreamError(500), page("19")]
            process(self.db, claim(self.db))
            self.assertTrue(self.http.call_args_list[0].args[1]["with_replies"])
            self.assertEqual(self.target()["head_ids"], ["19"])
            self.db.execute("UPDATE targets SET next_sync=now()")
            schedule(self.db)
        self.http.side_effect = [
            page("20", "19", cursor="first"),
            page("18", cursor="second"),
            page("17"),
        ]
        recovered = claim(self.db)
        self.assertTrue(recovered["payload"]["recent"])
        self.assertEqual(recovered["payload"]["headRoute"], "media")
        for _ in range(3):
            process(self.db, recovered)
            self.db.execute("UPDATE jobs SET run_after=now()")
            recovered = claim(self.db)
        self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='17'").fetchone())
        self.assertTrue(self.http.call_args.args[1]["with_replies"])
        self.assertEqual(self.http.call_args.args[1]["cursor"], "second")

    def test_each_listing_resumes_only_its_own_anchors_after_a_temporary_outage(self):
        def next_head():
            self.db.execute("UPDATE targets SET next_sync=now()")
            self.db.execute("UPDATE users SET fx_profile_checked_at=now()")
            schedule(self.db)
            return self.db.execute("""SELECT job_id FROM jobs WHERE payload->>'backlog'
                     IS DISTINCT FROM 'true' AND job_type='timeline' ORDER BY job_id DESC LIMIT 1""").fetchone()["job_id"]

        self.read(page("20", "19"))
        self.read(page())  # separate initial media listing
        media = next_head()
        self.http.side_effect = [UpstreamError(500), UpstreamError(500), page("16")]
        process(self.db, self.take(media))
        self.assertEqual(self.target()["head_ids"], ["16"])
        recovered = next_head()
        self.read(page("26", "20", cursor="first"), recovered)
        self.assertEqual(self.job(recovered)["payload"]["anchors"], ["19"])
        self.read(page("19", "18", cursor="more"), recovered)
        self.assertEqual(self.job(recovered)["state"], "succeeded")
        self.assertEqual(self.target()["head_ids"], ["26", "20"])

    def test_changing_user_id_or_resetting_a_target_forgets_previous_listing_heads(self):
        self.read(page("20"))
        self.read(page())
        for change in ("user_id='77',head_ids='{}'", "head_ids='{}'"):
            with self.subTest(change=change), self.db.transaction(force_rollback=True):
                self.db.execute("UPDATE targets SET next_sync=now()," + change)
                schedule(self.db)
                job = self.db.execute("SELECT payload FROM jobs WHERE job_type='timeline' ORDER BY job_id DESC LIMIT 1").fetchone()
                self.assertFalse(job["payload"].get("listingHeads"))
                self.assertFalse(job["payload"]["recent"])

    def test_invalid_cursor_does_not_discard_posts_or_cascade_forever(self):
        self.read(page("20", cursor=["broken"]))
        self.assertIsNotNone(self.db.execute("SELECT FROM posts WHERE post_id='20'").fetchone())
        self.assertEqual(self.progress()["state"], "invalid_cursor")
        self.assertEqual(self.target()["state"], "waiting")
        self.assertEqual(len(self.recoveries()), 2)

    def test_repeating_conversation_keeps_visible_rows_without_replaying_rankings(self):
        self.db.execute("UPDATE jobs SET state='paused'")
        queue(self.db, "status", "thread", {"id": "20", "source": "fxembed", "scope": "thread"})
        self.main = self.db.execute("SELECT job_id FROM jobs WHERE dedupe_key='thread'").fetchone()[
            "job_id"
        ]
        for index in range(2):
            params = self.read(
                {
                    "status": post("20", replies=9),
                    "replies": [post(str(30 + index), replying_to={"status": "20"})],
                    "cursor": {"bottom": "reused"},
                }
            )[1]
            self.assertEqual(params["ranking_mode"], "likes")
            self.assertEqual(params["cursor"], "reused" if index % 2 else None)
        self.assertEqual(self.job()["state"], "succeeded")
        self.assertIsNone(self.progress()["cursor"])
        self.assertEqual(self.progress()["reply_state"], "visible_only")
        self.assertEqual(self.progress()["reply_count"], 2)

    def test_author_assets_are_not_queued_for_automatic_enrichment(self):
        self.db.execute("UPDATE jobs SET state='paused'")
        queue(
            self.db,
            "status",
            "extra",
            {"id": "20", "source": "fxembed", "scope": "extra", "mark": "parent"},
        )
        self.http.side_effect = [
            {
                "status": post(
                    "20",
                    author={
                        "id": "9",
                        "screen_name": "sample",
                        "avatar_url": "https://pbs.twimg.com/profile_images/9.jpg",
                    },
                )
            }
        ]
        process(self.db, claim(self.db))
        self.assertIsNone(self.db.execute("SELECT FROM jobs WHERE job_type='download'").fetchone())

    def test_replayed_page_can_advance_when_upstream_repairs_the_token(self):
        self.read(page("20", cursor="first"))
        self.read(page("19", cursor="first"))
        self.read(page("19", cursor="fixed"))
        self.assertEqual(self.progress()["cursor"], "fixed")
        self.assertEqual(self.job()["state"], "ready")
        self.assertEqual(self.progress()["state"], "in_progress")

    def test_exhausted_retry_after_keeps_incrementals_and_never_skips_cooldown(self):
        self.read(page("20", cursor="first"))
        self.db.execute("UPDATE jobs SET attempts=max_attempts-1")
        handle_failure(self.db, self.take(), UpstreamError(503, 1800))
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(self.target()["last_success"])
        self.assertFalse(self.recoveries())
        self.assertEqual(self.progress()["cursor"], "first")
        self.db.execute("UPDATE targets SET next_sync=now()")
        schedule(self.db)
        self.assertIsNone(claim(self.db))

import unittest
from contextlib import nullcontext
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.jobs import claim, handle_failure, process, schedule
from worker.sources import SourceError, UpstreamError


def row(pid, name="folio", uid="87"):
    return {
        "id": pid,
        "type": "status",
        "author": {"id": uid, "screen_name": name, "protected": False},
        "text": "hello",
        "created_timestamp": 1789010000,
    }


class TimelineArchiveTest(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(self.db)))
        self.client = app.test_client()
        self.anchor = {"text": "@folio", "anchorPostId": "100"}
        self.http = self.enterContext(patch("worker.sources.request_json"))

    def target(self):
        return self.db.execute("SELECT * FROM targets WHERE handle='folio'").fetchone()

    def test_plain_profile_url_resolves_via_configured_mirror_then_uses_numeric_feed(
        self,
    ):
        self.client.post("/api/crawl", json={"text": "https://x.com/folio"})
        schedule(self.db)
        self.http.side_effect = [
            UpstreamError(404),
            {
                "user": {
                    "id": "87",
                    "screen_name": "Folio",
                    "statuses": 5,
                    "media_count": 1,
                }
            },
            UpstreamError(500),
            UpstreamError(500),
            {"results": [row("102")]},
        ]
        with patch.dict("os.environ", {"FXEMBED_PROFILE_ORIGIN": "https://fx.example.org"}):
            process(self.db, self.job())
        self.assertEqual(self.target()["user_id"], "87")
        self.assertEqual(
            self.http.call_args_list[1].args,
            ("https://fx.example.org/2/profile/folio", {"about_account": "1"}, {}),
        )
        self.assertEqual(
            self.http.call_args.args[0],
            "https://api.fxtwitter.com/2/profile/id:87/media",
        )
        progress = self.db.execute("SELECT state FROM source_progress").fetchone()
        self.assertEqual(progress["state"], "media_only")
        payload = self.db.execute(
            "SELECT payload FROM jobs WHERE job_type='timeline' AND NOT payload ? 'recoveryRoute'"
        ).fetchone()["payload"]
        self.assertEqual(payload["reportedStatuses"], 5)
        self.assertEqual(payload["reportedMedia"], 1)
        task = next(
            t for t in self.client.get("/api/crawl").json["jobs"] if not t.get("recoveryRoute")
        )
        self.assertEqual(
            (task["reportedStatuses"], task["reportedMedia"], task["archivedPosts"]),
            (5, 1, 1),
        )

    def test_profile_mirror_does_not_override_rate_limits_or_accept_other_authors(self):
        from worker.sources import resolve_account

        with patch.dict("os.environ", {"FXEMBED_PROFILE_ORIGIN": "https://fx.example.org"}):
            self.http.side_effect = [UpstreamError(429, 120)]
            with self.assertRaises(UpstreamError):
                resolve_account("fxembed", "folio")
            self.assertEqual(self.http.call_count, 1)
            self.http.side_effect = [
                UpstreamError(404),
                {"user": {"id": "87", "screen_name": "other"}},
            ]
            with self.assertRaises(SourceError):
                resolve_account("fxembed", "folio")

    def job(self):
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_type='timeline'")
        return claim(self.db)

    def enqueue(self):
        r = self.client.post("/api/crawl", json=self.anchor)
        self.assertEqual(r.status_code, 202)
        schedule(self.db)
        j = self.job()
        self.assertIsNotNone(j)
        self.assertEqual(j["payload"].get("anchorPostId"), "100")
        return j

    def test_empty_self_cursor_starts_media_with_a_fresh_cursor(self):
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            {"results": [row("100")], "cursor": {"bottom": "tail"}},
            {"results": [], "cursor": {"bottom": "tail"}},
            {"results": [row("99")], "cursor": {"bottom": "last"}},
            {"results": [], "cursor": {"bottom": "last"}},
        ]
        process(self.db, j)
        process(self.db, self.job())
        process(self.db, self.job())
        self.assertTrue(self.http.call_args.args[0].endswith("/id:87/media"))
        self.assertIsNone(self.http.call_args.args[1]["cursor"])
        process(self.db, self.job())
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(self.job())
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 2)

    def test_nonempty_self_cursor_preserves_checkpoint_and_allows_incrementals(self):
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            {"results": [row("100")], "cursor": {"bottom": "tail"}},
            {"results": [row("99")], "cursor": {"bottom": "tail"}},
        ]
        process(self.db, j)
        process(self.db, self.job())
        self.assertEqual(self.target()["state"], "waiting")
        self.assertEqual(
            self.db.execute("SELECT state FROM source_progress").fetchone()["state"], "repeated_cursor"
        )

    def test_anchor_validation(self):
        for data in [
            {"text": "@folio\n@also", "anchorPostId": "100"},
            {"text": "@folio", "anchorPostId": "1/x"},
            {"text": "https://x.com/i/status/100", "anchorPostId": "1"},
        ]:
            self.assertEqual(self.client.post("/api/crawl", json=data).status_code, 400)
        self.assertIsNone(self.target())
        j = self.enqueue()
        self.http.return_value = {"status": row("100", "someone")}
        with self.assertRaises(SourceError):
            process(self.db, j)
        self.assertIsNone(self.target()["user_id"])
        self.assertEqual(self.http.call_count, 1)
        self.assertIsNone(self.db.execute("SELECT post_id FROM posts").fetchone())

    def test_failed_handle_is_recovered_by_public_author_and_media_cursor(self):
        self.client.post("/api/targets", json={"handle": "folio"})
        schedule(self.db)
        old = self.job()
        handle_failure(self.db, old, UpstreamError(404))
        j = self.enqueue()
        self.assertEqual(j["job_id"], old["job_id"])
        self.http.side_effect = [
            {"status": row("100")},
            UpstreamError(500),
            UpstreamError(500),
            {"results": [row("102"), row("100")], "cursor": {"bottom": "older"}},
            {"results": [row("99")], "cursor": {"bottom": "tail"}},
            {"results": [], "cursor": {"bottom": "empty1"}},
            {"results": [], "cursor": {"bottom": "empty2"}},
        ]
        process(self.db, j)
        self.assertEqual(self.target()["user_id"], "87")
        self.assertEqual(self.http.call_args_list[1].args[1].get("with_replies"), "true")
        self.assertNotIn("with_replies", self.http.call_args_list[2].args[1])
        self.assertTrue(self.http.call_args.args[0].endswith("/id:87/media"))
        self.assertEqual(self.client.post("/api/crawl", json=self.anchor).json["duplicates"], 1)
        process(self.db, self.job())
        self.assertEqual(self.http.call_args.args[1]["cursor"], "older")
        process(self.db, self.job())
        process(self.db, self.job())
        article = self.job()
        self.assertEqual(article["payload"]["recoveryRoute"], "articles")
        page = self.db.execute("SELECT * FROM source_progress").fetchone()
        self.assertEqual(
            (page["pages"], page["state"], page["endpoint"]),
            (4, "media_only", "fxembed-v2-profile-media"),
        )
        self.assertIsNone(page["cursor"])
        self.http.side_effect = [{"results": []}]
        process(self.db, article)
        self.assertIsNone(self.http.call_args.args[1]["cursor"])
        self.assertIsNone(self.job())
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 3)

    def test_pinned_subject_and_backfill_do_not_advance_when_mismatch_or_limited(self):
        self.db.execute("INSERT INTO targets(handle,user_id,source) VALUES ('folio','300','fxembed')")
        j = self.enqueue()
        self.http.return_value = {"status": row("100")}
        with self.assertRaises(SourceError):
            process(self.db, j)
        self.assertEqual(self.target()["user_id"], "300")
        self.assertEqual(self.http.call_count, 1)
        self.http.side_effect = [
            {"status": row("100", uid="300")},
            UpstreamError(429, 90),
        ]
        with self.assertRaises(UpstreamError):
            process(self.db, j)
        self.assertEqual(self.http.call_count, 3)

    def test_full_pass_supplements_media_and_preserves_initial_cursor_on_budget(self):
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            {"results": [row("100")], "cursor": {"bottom": "older"}},
            {"results": [row("90")]},
            {"results": [row("80")]},
        ]
        with patch.dict("os.environ", ARCHIVE_PAGES_PER_RUN="1", ARCHIVE_PAGE_INTERVAL="2"):
            process(self.db, j)
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNone(self.target()["last_success"])
        self.assertIsNotNone(
            self.db.execute(
                """SELECT FROM jobs WHERE state='ready' AND last_error_code='page_budget'
               AND payload->>'backlog'='true' AND run_after=now()+interval '2 seconds' AND attempts=0"""
            ).fetchone()
        )
        schedule(self.db)
        self.assertIsNone(claim(self.db))
        process(self.db, self.job())
        self.assertEqual(self.http.call_args.args[1]["cursor"], "older")
        process(self.db, self.job())
        self.assertTrue(self.http.call_args.args[0].endswith("/id:87/media"))
        self.assertIsNone(self.http.call_args.args[1]["cursor"])
        self.assertEqual(self.target()["state"], "waiting")
        self.assertEqual(self.db.execute("SELECT count(*) n FROM posts").fetchone()["n"], 3)
        self.assertEqual(self.target()["head_ids"], ["100"])

    def test_cursor_error_does_not_change_endpoint_or_restart(self):
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            {"results": [row("100")], "cursor": {"bottom": "older"}},
            UpstreamError(500),
        ]
        process(self.db, j)
        with self.assertRaises(UpstreamError):
            process(self.db, self.job())
        self.assertEqual(self.http.call_count, 3)
        self.assertEqual(
            self.db.execute("SELECT cursor FROM source_progress").fetchone()["cursor"],
            "older",
        )

    def test_regular_status_fallback_marks_missing_replies_and_only_expedites_first_recheck(self):
        job = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            UpstreamError(500),
            {"results": [row("100")]},
            {"results": []},
            UpstreamError(500),
            {"results": [row("100")]},
        ]
        with patch.dict("os.environ", {"ARCHIVE_SYNC_SECONDS": "3600"}):
            process(self.db, job)
            process(self.db, self.job())
            self.assertEqual(self.client.get("/api/crawl").json["jobs"][0]["progress"], "posts_only")
            self.assertTrue(
                self.db.execute(
                    "SELECT next_sync-clock_timestamp() BETWEEN interval '4 minutes' AND interval '5 minutes' AS due FROM targets"
                ).fetchone()["due"]
            )
            self.db.execute("UPDATE targets SET next_sync=now()")
            schedule(self.db)
            process(self.db, self.job())
            self.assertTrue(
                self.db.execute(
                    "SELECT next_sync=now()+interval '1 hour' AS due FROM targets"
                ).fetchone()["due"]
            )

    def test_recovered_status_listing_must_cross_old_media_head(self):
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            UpstreamError(500),
            UpstreamError(500),
            {"results": [row("100")]},
            {"results": [row("105"), row("100")], "cursor": {"bottom": "second"}},
            {"results": [row("98")], "cursor": {"bottom": "old"}},
            {"results": [row("1")]},
            {"results": [row("100")]},
        ]
        process(self.db, j)
        self.db.execute("UPDATE targets SET next_sync=now()")
        schedule(self.db)
        process(self.db, self.job())
        process(self.db, self.job())
        self.assertEqual(self.target()["state"], "syncing")
        process(self.db, self.job())
        self.assertEqual(self.http.call_args.args[1]["cursor"], "old")
        process(self.db, self.job())
        self.assertTrue(self.http.call_args.args[0].endswith("/id:87/media"))
        self.assertEqual(self.target()["state"], "waiting")
        self.assertIsNotNone(self.db.execute("SELECT 1 FROM posts WHERE post_id='1'").fetchone())

    def test_excluded_bad_row_keeps_variant_on_a_partial_media_page(self):
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('99')")
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            UpstreamError(500),
            UpstreamError(500),
            {"results": [row("100"), {"id": "99"}], "cursor": {"bottom": "older"}},
            {"results": [row("98")]},
        ]
        process(self.db, j)
        process(self.db, self.job())
        self.assertTrue(self.http.call_args.args[0].endswith("/id:87/media"))
        self.assertEqual(self.http.call_args.args[1]["cursor"], "older")

    def test_wrong_owner_never_ingested_on_partial_page(self):
        j = self.enqueue()
        self.http.side_effect = [
            {"status": row("100")},
            {"results": [row("101", "other", "91"), {"id": "99"}]},
        ]
        with self.assertRaisesRegex(SourceError, "owner"):
            process(self.db, j)
        self.assertIsNone(self.db.execute("SELECT post_id FROM posts").fetchone())

    def test_replies_feed_contains_parent_context_and_reposts_but_counts_only_subject(self):
        job = self.enqueue()
        parent = row("92", "elsewhere", "91")
        reply = {**row("100"), "replying_to": {"status": "92"}}
        repost = {**row("73", "other", "65"), "reposted_by": {"id": "87", "screen_name": "folio"}}
        self.http.side_effect = [
            {"status": reply},
            {"results": [parent, reply, repost]},
            {"results": []},
        ]
        process(self.db, job)
        self.assertEqual(self.target()["head_ids"], ["100", "73"])
        process(self.db, self.job())
        self.assertEqual(self.client.get("/api/crawl").json["jobs"][0]["archivedPosts"], 2)
        self.assertEqual(self.client.get("/api/posts/100").json["parent"]["id"], "92")
        self.assertEqual(self.target()["state"], "waiting")

    def test_mixed_feed_keeps_verified_posts_without_unrelated_quotes_or_authors(self):
        job = self.enqueue()
        other = {**row("99", "unrelated", "73"), "quote": row("80", "outsider", "33")}
        self.http.side_effect = [
            {"status": row("100")},
            {"results": [other, {**row("100"), "quote": row("97", "quoted", "34")}]},
        ]
        process(self.db, job)
        self.assertEqual(self.target()["head_ids"], ["100"])
        self.assertEqual(
            {item["user_id"] for item in self.db.execute("SELECT user_id FROM users")},
            {"87", "34"},
        )
        self.assertIsNone(self.db.execute("SELECT FROM posts WHERE post_id IN ('99','80')").fetchone())

    def test_excluded_or_private_seed_cannot_establish_identity(self):
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('99')")
        response = self.client.post("/api/crawl", json={**self.anchor, "anchorPostId": "99"})
        self.assertEqual(response.json["excluded"], 1)
        self.assertIsNone(self.target())
        j = self.enqueue()
        private = row("100")
        private["author"]["protected"] = True
        self.http.return_value = {"status": private}
        with self.assertRaises(SourceError):
            process(self.db, j)
        self.assertIsNone(self.target()["user_id"])
        self.assertEqual(self.http.call_count, 1)

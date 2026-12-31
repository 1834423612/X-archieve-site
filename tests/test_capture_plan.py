from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import capture_plan, jobs, reader
from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page


class CapturePlan(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.client = app.test_client()

    def add(self, name, options):
        return self.client.post(
            "/api/crawl", json={"text": name, "strategies": [options]}
        )

    def test_related_preview_uses_saved_identity_and_never_attributes_by_url_alone(self):
        ingest_page(self.db, {"posts": [
            {"id": "81", "author": {"id": "1", "name": "A", "handle": "alpha"}, "text": "a"},
            {"id": "83", "author": {"id": "2", "name": "B", "handle": "beta"}, "text": "b"},
        ]})
        endpoint = "/api/crawl/preview"
        with patch("worker.capture_plan.preview", return_value=None) as lookup:
            result = self.client.post(endpoint, json={"text": "x.com/Alpha/status/82", "related": ["81", "83"]})
            self.assertEqual(result.status_code, 200)
            self.assertEqual(result.json["known"]["83"]["id"], "2")
            self.assertEqual(result.json["known"]["81"]["id"], "1")
            self.assertNotIn("82", result.json["known"])
            lookup.assert_not_called()
            for invalid in (["-1"], ["x"], "12", [2], ["1"] * 50, [True], [[]]):
                r = self.client.post(endpoint, json={"text": "@alpha", "related": invalid})
                self.assertEqual(r.status_code, 400)
            lookup.return_value = None
            self.client.post(endpoint, json={"text": "x.com/i/status/82", "related": ["81"]})
            lookup.assert_called_once()

    def test_preview_read_only_and_policy_on_new_targets_only(self):
        with patch(
            "worker.sources.public_profile",
            return_value={
                "screen_name": "Alpha",
                "id": "88",
                "name": "Alice",
                "avatar_url": "https://pbs.twimg.com/profile_images/12/preview.jpg",
            },
        ) as profile:
            author = self.client.post(
                "/api/crawl/preview", json={"text": "@Alpha"}
            ).json["author"]
            self.assertEqual(author["name"], "Alice")
            self.assertTrue(author["previewAvatar"].endswith("preview.jpg"))
            profile.assert_called_once_with("alpha", official_only=True)
        self.assertFalse(self.db.execute("SELECT FROM targets").fetchall())
        for invalid in (
            {"comments": "false"},
            {"user": True},
            dict.fromkeys(capture_plan.KINDS, False),
        ):
            self.assertEqual(self.add("@alpha", invalid).status_code, 400)
        policy = {"repost": False, "reply": False, "comments": False}
        self.assertEqual(self.add("@alpha", policy).status_code, 202)
        self.assertEqual(self.add("@Alpha", {}).json["duplicates"], 1)
        self.assertEqual(
            self.db.execute("SELECT capture_policy FROM targets").fetchone()[
                "capture_policy"
            ],
            policy,
        )
        self.db.execute("UPDATE targets SET user_id='88'")
        jobs.schedule(self.db)
        job = jobs.claim(self.db)
        author = {"id": "88", "handle": "alpha"}
        items = [
            {"id": "31", "author": author, "text": "original"},
            {
                "id": "32",
                "kind": "repost",
                "owner": author,
                "author": {"id": "89"},
                "text": "share",
            },
            {"id": "33", "author": {"id": "89"}, "_context": True, "text": "quote"},
            {"id": "34", "kind": "reply", "author": author, "text": "reply"},
        ]
        with (
            patch("worker.jobs.anchored_page", return_value=(items, None, "replies")),
            patch("worker.jobs.fetch_page", return_value=(items, None)),
            patch("worker.jobs.reply_queue.observe") as observe,
        ):
            jobs.process(self.db, job)
            observe.assert_not_called()
        self.assertEqual(
            [r["post_id"] for r in self.db.execute("SELECT post_id FROM posts")], ["31"]
        )

    def test_single_sync_finishes_the_run_without_a_later_timer_or_shared_policy_overwrite(self):
        response = self.client.post("/api/crawl", json={
            "text": "https://x.com/alpha\n@beta\nhttps://x.com/gamma/status/77",
            "strategies": [{"scheduled": False, "repost": False}, {}, {"comments": False}],
        })
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.json["added"], 2)
        self.assertEqual(self.add("@Alpha", {"scheduled": True}).json["duplicates"], 1)
        for _ in range(2):
            job = jobs.claim(self.db, lane="source")
            self.assertEqual(job["job_type"], "timeline")
            jobs.release(self.db, job, "succeeded")
        self.db.execute("UPDATE targets SET next_sync=now()-interval '2 days'")
        for _ in range(3):
            jobs.schedule(self.db)
        targets = {t["handle"]: t for t in self.client.get("/api/status").json["targets"]}
        self.assertEqual(targets["alpha"]["capturePolicy"], {"scheduled": False, "repost": False})
        self.assertEqual(targets["alpha"]["state"], "waiting")
        self.assertIsNone(targets["alpha"]["nextSync"])
        self.assertTrue(targets["alpha"]["lastSuccess"])
        self.assertEqual(targets["beta"]["state"], "syncing")
        self.assertTrue(targets["beta"]["nextSync"])
        self.assertEqual(self.timeline_count("alpha"), 1)
        self.assertEqual(self.timeline_count("beta"), 2)
        # Manual sync remains available without silently restoring the timer.
        self.assertEqual(self.client.post("/api/targets/alpha/sync", json={}).status_code, 200)
        jobs.schedule(self.db)
        self.assertEqual(self.timeline_count("alpha"), 2)
        self.assertTrue(self.db.execute(
            """SELECT 1 FROM targets WHERE handle='alpha' AND capture_policy->>'scheduled'='false'"""
        ).fetchone())

    def timeline_count(self, handle):
        return self.db.execute(
            "SELECT count(*) n FROM jobs WHERE job_type='timeline' AND payload->>'handle'=%s", (handle,)
        ).fetchone()["n"]

    def test_one_time_change_between_pages_keeps_current_cursor_without_requesting_a_fresh_head(self):
        self.assertEqual(self.add("@alpha", {"reply": False, "comments": False}).status_code, 202)
        self.db.execute("UPDATE targets SET user_id='88' WHERE handle='alpha'")
        first = jobs.claim(self.db, lane="source")
        author = {"id": "88", "handle": "alpha"}
        page = [{"id": "53", "author": author, "text": "new"}]
        with patch("worker.jobs.anchored_page", return_value=(page, "next", "replies")):
            jobs.process(self.db, first)
        policy = {"scheduled": False, "reply": False, "comments": False}
        self.assertEqual(self.client.post(
            "/api/targets/alpha/policy", json={"strategy": policy}
        ).status_code, 200)
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_id=%s", (first["job_id"],))
        second = jobs.claim(self.db, lane="source")
        self.assertEqual(second["job_id"], first["job_id"])
        page = [{"id": "52", "author": author, "text": "older"},
                {"id": "51", "kind": "reply", "author": author, "text": "no reply"}]
        with patch("worker.jobs.anchored_page", return_value=(page, None, "replies")) as fetch:
            jobs.process(self.db, second)
        self.assertEqual(fetch.call_args.args, ("88", "next", "replies"))
        # A supplementary media page still belongs to this run, even if
        # the timer has been switched off while processing a prior page.
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_id=%s", (first["job_id"],))
        last = jobs.claim(self.db, lane="source")
        self.assertEqual(last["job_id"], first["job_id"])
        self.assertEqual(last["payload"]["profileRoute"], "media")
        with patch("worker.jobs.anchored_page", return_value=([], None, "media")):
            jobs.process(self.db, last)
        self.db.execute("UPDATE targets SET next_sync=now()-interval '2 days'")
        jobs.schedule(self.db)
        self.assertEqual(self.timeline_count("alpha"), 1)
        self.assertEqual(
            self.db.execute("SELECT post_id FROM posts ORDER BY post_id").fetchall(),
            [{"post_id": "52"}, {"post_id": "53"}],
        )
        target = self.client.get("/api/status").json["targets"][0]
        self.assertEqual(target["capturePolicy"], policy)
        self.assertIsNone(target["nextSync"])
        self.assertTrue(target["lastSuccess"])

    def test_schedule_only_change_preserves_lease_content_policy_and_legacy_edits(self):
        self.assertEqual(self.add("@alpha", {"reply": False}).status_code, 202)
        j = jobs.claim(self.db, lane="source")
        with patch("worker.api.private_runs.restart_for_policy") as restart:
            res = self.client.post("/api/targets/alpha/policy", json={
                "strategy": {"scheduled": False, "reply": False},
            })
            self.assertEqual(res.status_code, 200)
            restart.assert_not_called()
        jobs.fence(self.db, j)
        jobs.release(self.db, j, "succeeded", partial=True)
        self.db.execute("UPDATE targets SET next_sync=now()-interval '1 second'")
        # A content-only update from an older tab cannot turn the timer back on.
        res = self.client.post("/api/targets/alpha/policy", json={"strategy": {"comments": False}})
        self.assertEqual(res.json["capturePolicy"], {"comments": False, "scheduled": False})
        jobs.schedule(self.db)
        self.assertEqual(self.timeline_count("alpha"), 1)
        with patch("worker.api.private_runs.restart_for_policy") as restart:
            res = self.client.post("/api/targets/alpha/policy", json={
                "strategy": {"comments": False, "scheduled": True},
            })
            restart.assert_not_called()
        self.assertEqual(res.json["capturePolicy"], {"comments": False})
        jobs.schedule(self.db)
        self.assertEqual(self.timeline_count("alpha"), 2)

    def test_anchor_uses_one_time_strategy_only_when_adding_a_new_target(self):
        options = {"scheduled": False, "repost": False}
        res = self.client.post("/api/crawl", json={
            "text": "@alpha", "anchorPostId": "101", "strategies": [options],
        })
        self.assertEqual(res.status_code, 202)
        self.assertEqual(res.json["added"], 1)
        self.assertEqual(
            self.db.execute("SELECT capture_policy FROM targets WHERE handle='alpha'").fetchone()["capture_policy"],
            options,
        )

    def test_one_time_sync_is_only_a_boolean_account_option(self):
        for name, value in (("@alpha", "false"), ("@alpha", 0), ("https://x.com/alpha/status/99", False)):
            self.assertEqual(self.add(name, {"scheduled": value}).status_code, 400)
        self.assertEqual(self.client.post("/api/crawl", json={
            "text": "@alpha\n@ALPHA", "strategies": [{"scheduled": False}, {"scheduled": True}],
        }).status_code, 400)
        self.assertEqual(self.timeline_count("alpha"), 0)

    def test_anchor_checkpoint_honors_policy_changed_during_the_lookup(self):
        response = self.client.post(
            "/api/crawl", json={"text": "@alpha", "anchorPostId": "21"}
        )
        self.assertEqual(response.status_code, 202)
        job = jobs.claim(self.db, lane="source")
        author = {"id": "88", "handle": "alpha"}

        def resolve(name, pid, uid):
            self.db.execute(
                """UPDATE targets SET capture_policy='{"original":false}' WHERE handle=%s""",
                (name,),
            )
            return author["id"], [{"id": pid, "author": author, "text": "seed"}]

        reply = {"id": "22", "author": author, "text": "reply", "kind": "reply"}
        with (
            patch.object(self.db, "commit") as checkpoint,
            patch("worker.jobs.resolve_anchor", side_effect=resolve),
            patch("worker.jobs.anchored_page", return_value=([reply], "next", "replies")),
        ):
            jobs.process(self.db, job, early_profile=True)
        checkpoint.assert_called_once()
        self.assertEqual(job["payload"]["anchorUserId"], "88")
        self.assertEqual(
            self.db.execute("SELECT post_id FROM posts").fetchall(), [{"post_id": "22"}]
        )

    def test_reclaimed_timeline_keeps_cursor_and_uses_changed_policy(self):
        self.assertEqual(self.add("@alpha", {"reply": False}).status_code, 202)
        self.db.execute("UPDATE targets SET user_id='88' WHERE handle='alpha'")
        jobs.schedule(self.db)
        job = jobs.claim(self.db, lane="source")
        author = {"id": "88", "handle": "alpha"}
        first = {"id": "31", "author": author, "text": "saved"}
        with patch("worker.jobs.anchored_page", return_value=([first], "next", "replies")):
            jobs.process(self.db, job)
        response = self.client.post(
            "/api/targets/alpha/policy", json={"strategy": {"original": False, "comments": False}}
        )
        self.assertEqual(response.status_code, 200)
        self.db.execute("UPDATE jobs SET run_after=now() WHERE job_id=%s", (job["job_id"],))
        resumed = jobs.claim(self.db, lane="source")
        self.assertEqual(resumed["job_id"], job["job_id"])
        self.assertGreater(resumed["lease_token"], job["lease_token"])
        page = [
            {"id": "32", "author": author, "text": "skip"},
            {"id": "33", "author": author, "text": "save", "kind": "reply"},
        ]
        with (
            patch("worker.jobs.anchored_page", return_value=(page, "older", "replies")) as fetch,
            patch("worker.jobs.reply_queue.observe") as observe,
        ):
            jobs.process(self.db, resumed)
        self.assertEqual(fetch.call_args.args, ("88", "next", "replies"))
        observe.assert_not_called()
        self.assertEqual(
            self.db.execute("SELECT post_id FROM posts ORDER BY post_id").fetchall(),
            [{"post_id": "31"}, {"post_id": "33"}],
        )

    def test_change_policy_preserves_archived_posts(self):
        self.add("@alpha", {})
        ingest_page(
            self.db, {"posts": [{"id": "12", "author": {"id": "1"}, "text": "keep"}]}
        )
        path = "/api/targets/alpha/policy"
        self.assertEqual(
            self.client.post(path, json={"strategy": {"repost": 0}}).status_code, 400
        )
        for setting in ({"repost": False, "comments": False}, {}):
            self.assertEqual(
                self.client.post(path, json={"strategy": setting}).status_code, 200
            )
            self.assertEqual(
                self.client.get("/api/status").json["targets"][0]["capturePolicy"],
                setting,
            )
            self.assertEqual(
                self.client.get("/api/feed").json["posts"][0]["text"], "keep"
            )

    def test_articles_are_separate_even_in_a_mixed_page_or_preview(self):
        post = {"id": "1", "kind": "original", "text": "ordinary"}
        article = {"id": "2", "kind": "original", "article": "long form"}
        preview = {"id": "3", "_evidence": {"article": {"title": "short"}}}
        context = {"id": "4", "_context": True}
        rt = {"id": "5", "kind": "repost", "_original": article}
        rows = [post, article, context, preview, rt]
        self.assertEqual(capture_plan.selected(rows, {"article": False}), [post])
        # Legacy opt-out never expands the selected content.
        self.assertEqual(capture_plan.selected(rows, {"original": False}), [])
        only = {"original": False, "reply": False, "repost": False, "article": True}
        self.assertEqual(capture_plan.selected(rows, only), [article, context, preview])
        self.assertEqual(self.add("@alpha", only).status_code, 202)
        self.assertEqual(self.db.execute("SELECT capture_policy FROM targets").fetchone()["capture_policy"], only)
        with self.assertRaises(ValueError):
            capture_plan.policies([("handle", "alpha")], [{**only, "article": False}])
        with self.assertRaises(ValueError):
            capture_plan.policies([("post", "1")], [{"article": True}])

    def test_disabled_articles_prevent_sweeps_even_after_legacy_policy_edit(self):
        self.assertEqual(self.add("@alpha", {"article": False}).status_code, 202)
        result = self.client.post("/api/targets/alpha/policy", json={"strategy": {"comments": False}})
        self.assertEqual(result.json["capturePolicy"], {"comments": False, "article": False})
        job = jobs.claim(self.db)
        p = {**job["payload"], "anchorUserId": "42", "profileRoute": "media"}
        jobs.schedule_sweeps(self.db, job, p)
        self.assertEqual([row["route"] for row in self.db.execute(
            "SELECT payload->>'recoveryRoute' AS route FROM jobs WHERE payload ? 'recoveryRoute'"
        )], ["statuses"])

    def test_article_only_head_requests_only_that_listing_and_does_not_expand(self):
        only = {"original": False, "reply": False, "repost": False, "article": True}
        self.assertEqual(self.add("@alpha", only).status_code, 202)
        job = jobs.claim(self.db)
        with (
            patch("worker.jobs.public_profile", return_value={"id": "88", "screen_name": "alpha"}),
            patch("worker.jobs.anchored_page", return_value=([], None, "articles")) as read,
            patch("worker.jobs.fetch_page", side_effect=AssertionError("unscoped listing")),
        ):
            jobs.process(self.db, job)
        self.assertEqual(read.call_args.args[:3], ("88", None, "articles"))
        self.assertFalse(self.db.execute("SELECT 1 FROM jobs WHERE state IN ('leased','ready')").fetchone())

    def test_switch_off_retires_queued_article_and_excludes_stale_claims(self):
        self.add("@alpha", {})
        job = jobs.claim(self.db)
        p = {**job["payload"], "anchorUserId": "42", "profileRoute": "media"}
        jobs.schedule_sweeps(self.db, job, p, articles_only=True)
        result = self.client.post("/api/targets/alpha/policy", json={"strategy": {"article": False}})
        self.assertEqual(result.status_code, 200)
        self.assertFalse(self.db.execute(
            "SELECT 1 FROM jobs WHERE payload->>'profileRoute'='articles' AND state IN ('ready','leased')"
        ).fetchone())
        self.assertEqual(self.db.execute(
            "SELECT state FROM jobs WHERE job_id=%s", (job["job_id"],)
        ).fetchone()["state"], "leased")

    def test_status_skips_conversation(self):
        self.assertEqual(
            self.add(
                "https://x.com/author/status/189", {"comments": False}
            ).status_code,
            202,
        )
        job = jobs.claim(self.db)
        with patch(
            "worker.sources.request_json",
            return_value={
                "code": 200,
                "status": {
                    "id": "189",
                    "text": "root",
                    "author": {"id": "4", "screen_name": "author"},
                },
                "replies": [{"id": "190"}],
            },
        ) as http:
            jobs.process(self.db, job)
            self.assertEqual(http.call_count, 1)
            self.assertTrue(http.call_args.args[0].endswith("/2/status/189"))
        self.assertEqual(
            [r["post_id"] for r in self.db.execute("SELECT post_id FROM posts")],
            ["189"],
        )

    def test_head_comparison_skips_post_hydration(self):
        def insert(pid):
            ingest_page(
                self.db, {"posts": [{"id": pid, "author": {"id": "1"}, "text": "post"}]}
            )

        insert("1")
        head = str(reader.feed(self.db, {})["posts"][0]["eventId"])
        with patch("worker.reader._attach_context") as hydrate:
            self.assertEqual(
                reader.feed(self.db, {"checkHead": head}), {"unchanged": True}
            )
            hydrate.assert_not_called()
        insert("2")
        self.assertEqual(len(reader.feed(self.db, {"checkHead": head})["posts"]), 2)

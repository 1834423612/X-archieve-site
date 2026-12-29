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

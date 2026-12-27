from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import test_media_cleanup
from PIL import Image

from worker.ingest import ingest_page
from worker.journal import journal_dir
from worker.media import collect_replica, local_path, publish_file, readable


class AuthorCleanupTests(test_media_cleanup.MediaFixture):
    url = "/api/accounts/999/cleanup"

    def preview(self, ids):
        result = self.client.post(self.url + "/preview", json={"ids": ids})
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(set(result.json["ids"]), set(ids))
        self.assertTrue(result.json["expiresAt"])
        return result.json

    def confirm(self, ids, token):
        return self.client.post(self.url + "/confirm", json={"ids": ids, "token": token})

    def test_only_authored_events_can_be_selected(self):
        other = {"id": "777", "handle": "another"}
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **self.post,
                        "id": "913",
                        "author": other,
                        "owner": self.post["author"],
                        "kind": "repost",
                    },
                    {**self.post, "id": "914", "quoteId": "912", "text": "selected quote"},
                    {
                        **self.post,
                        "id": "915",
                        "replyTo": "912",
                        "kind": "reply",
                        "text": "selected reply",
                    },
                    {**self.post, "id": "916", "author": other, "replyTo": "912", "kind": "reply"},
                    *[{**self.post, "id": str(1000 + i)} for i in range(40)],
                ]
            },
        )
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        result = response.json
        self.assertEqual(result["total"], 43)
        more = self.client.get(self.url + "?cursor=" + result["nextCursor"]).json
        self.assertIsNone(more["nextCursor"])
        posts = result["posts"] + more["posts"]
        self.assertEqual(len({p["id"] for p in posts}), 43)
        self.assertNotIn("913", [p["id"] for p in posts])
        self.assertNotIn("916", [p["id"] for p in posts])
        self.assertEqual(
            self.client.get(self.url + "?q=selected&kind=quote").json["posts"][0]["id"], "914"
        )
        self.assertEqual(self.client.get(self.url + "?kind=reply").json["total"], 1)
        self.assertEqual(self.client.get(self.url + "?cursor=bad").status_code, 400)
        for ids in [[], ["912", "912"], list(map(str, range(101))), [912]]:
            self.assertEqual(self.client.post(self.url + "/preview", json={"ids": ids}).status_code, 400)
        for pid in ["913", "916", "123"]:
            self.assertEqual(
                self.client.post(self.url + "/preview", json={"ids": ["912", pid]}).status_code, 409
            )
        self.assertEqual(self.client.get("/api/posts/912").status_code, 200)

    def test_preview_is_read_only_and_bound_to_author_posts_and_visible_state(self):
        ingest_page(self.db, {"posts": [{**self.post, "id": "913"}]})
        ids = ["912", "913"]
        plan = self.preview(ids)
        self.assertFalse((journal_dir() / "912").exists())
        self.assertEqual(self.confirm(ids, str(uuid4())).status_code, 409)
        self.assertEqual(self.confirm(["912"], plan["token"]).status_code, 409)
        self.assertEqual(
            self.client.post("/api/accounts/888/cleanup/confirm", json=plan).status_code, 409
        )
        ingest_page(self.db, {"posts": [{**self.post, "text": "Edited since preview"}]})
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        self.assertFalse((journal_dir() / "912").exists())
        plan = self.preview(ids)
        self.db.execute(
            "UPDATE author_cleanup_previews SET expires_at=clock_timestamp()-interval '1 second'"
        )
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        done = self.confirm(ids[::-1], plan["token"])
        self.assertEqual(done.status_code, 200)
        self.assertEqual(self.confirm(ids, plan["token"]).json, done.json)
        self.assertEqual(done.json["excluded"], ids)
        self.assertEqual(ingest_page(self.db, {"posts": [self.post]})["excluded"], 1)
        self.assertEqual(self.client.get(self.url).json["total"], 0)
        # A transport retry after releasing one post cannot delete the later capture.
        self.assertEqual(self.client.delete("/api/exclusions/x/912").status_code, 200)
        self.assertEqual(ingest_page(self.db, {"posts": [self.post]})["saved"], 1)
        self.assertEqual(self.confirm(ids, plan["token"]).json, done.json)
        self.assertEqual(self.client.get("/api/posts/912").status_code, 200)

    def test_changed_marks_or_offline_exports_require_a_new_preview(self):
        ids = ["912"]
        plan = self.preview(ids)
        self.assertEqual(plan["affectedExports"], 0)
        self.client.put("/api/posts/912/marks", json={"bookmarked": True})
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        export = uuid4()
        self.db.execute(
            """WITH pending AS (
                INSERT INTO jobs(job_type,dedupe_key) VALUES ('export','test') RETURNING job_id
            ) INSERT INTO reading_exports(export_id,account_id,job_id)
              SELECT %s,'999',job_id FROM pending""",
            (export,),
        )
        self.db.execute("INSERT INTO reading_export_posts VALUES (%s,'912')", (export,))
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        self.assertEqual(plan["affectedExports"], 1)
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 200)
        self.assertIsNotNone(
            self.db.execute(
                "SELECT revoked_at FROM reading_exports WHERE export_id=%s", (export,)
            ).fetchone()["revoked_at"]
        )

    def test_maximum_batch_excludes_only_selected_posts(self):
        ids = [str(1800 + i) for i in range(100)]
        posts = [{**self.post, "id": pid} for pid in ids]
        ingest_page(self.db, {"posts": posts})
        plan = self.preview(ids)
        self.assertEqual(self.confirm(ids, plan["token"]).json["excluded"], ids)
        self.assertEqual(ingest_page(self.db, {"posts": posts})["excluded"], 100)
        self.assertEqual(self.client.get(self.url).json["total"], 1)

    def test_zero_copy_across_distinct_urls_then_collect_last_reference(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "same.png"
            Image.new("RGB", (7, 9)).save(file)
            ingest_page(self.db, {"posts": [self.with_media("913"), self.with_media("914")]})
            a, b = self.variant("913"), self.variant("914")
            rid = publish_file(self.db, a, file)
            plan = self.preview(["913"])
            self.assertEqual(plan["reclaimableBytes"], file.stat().st_size)
            self.assertEqual(publish_file(self.db, b, file), rid)
            self.assertEqual(self.confirm(["913"], plan["token"]).status_code, 409)
            both = self.preview(["913", "914"])
            self.assertEqual(both["reclaimableObjects"], 1)
            self.assertEqual(both["reclaimableBytes"], file.stat().st_size)
            plan = self.preview(["913"])
            self.assertEqual(plan["sharedObjects"], 1)
            self.assertEqual(self.confirm(["913"], plan["token"]).json["cleanup"], {})
            replica = readable(self.db, b)
            self.assertEqual(replica["replica_id"], rid)
            location = local_path(replica["location_key"])
            self.assertTrue(location.is_file())
            plan = self.preview(["914"])
            self.assertEqual(self.confirm(["914"], plan["token"]).json["cleanup"], {"ready": 1})
            collect_replica(self.db, rid)
            self.assertFalse(location.exists())
            self.assertIsNone(
                self.db.execute(
                    "SELECT replica_id FROM object_replicas WHERE replica_id=%s", (rid,)
                ).fetchone()
            )

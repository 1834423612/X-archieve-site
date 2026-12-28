from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar
from unittest.mock import patch
from uuid import uuid4

import test_media_cleanup
from PIL import Image

from worker.ingest import ingest_page
from worker.journal import journal_dir
from worker.media import publish_file, readable


class SelectionCleanupTests(test_media_cleanup.MediaFixture):
    url = "/api/cleanup"
    author_url = "/api/accounts/999/cleanup"
    other: ClassVar = {"id": "777", "name": "Other", "handle": "other"}

    def preview(self, ids):
        response = self.client.post(self.url + "/preview", json={"ids": ids})
        self.assertEqual(response.status_code, 200, response.json)
        self.assertEqual(response.json["ids"], sorted(ids))
        return response.json

    def confirm(self, ids, token):
        return self.client.post(
            self.url + "/confirm", json={"ids": ids, "token": token}
        )

    def test_only_selected_posts_are_removed_even_for_replies_and_quotes(self):
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **self.post,
                        "id": "913",
                        "author": self.other,
                        "kind": "reply",
                        "replyTo": "912",
                    },
                    {**self.post, "id": "914", "quoteId": "915"},
                    {**self.post, "id": "915", "author": self.other, "_context": True},
                    {**self.post, "id": "916", "quoteId": "915"},
                    {"id": "917", "text": "Imported without an account"},
                ]
            },
        )
        self.db.execute("DELETE FROM timeline_events WHERE displayed_post_id='915'")
        ids = ["917", "914", "913", "915"]
        plan = self.preview(ids)
        self.assertEqual(
            set(plan),
            {
                "ids",
                "token",
                "expiresAt",
                "affectedExports",
                "sharedObjects",
                "reclaimableObjects",
                "reclaimableBytes",
            },
        )
        self.assertFalse(any((journal_dir() / pid).exists() for pid in ids))
        result = self.confirm(ids[::-1], plan["token"])
        self.assertEqual(result.status_code, 200, result.json)
        self.assertEqual(
            set(result.json),
            {
                "operationId",
                "excluded",
                "sharedObjects",
                "reclaimableObjects",
                "reclaimableBytes",
                "cleanup",
            },
        )
        self.assertEqual(result.json["excluded"], sorted(ids))
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM exclusions WHERE fingerprints IS NOT NULL"
            ).fetchone()["n"],
            4,
        )
        self.assertTrue(all((journal_dir() / pid).exists() for pid in ids))
        saved = self.db.execute(
            "SELECT post_id FROM posts WHERE NOT is_stub ORDER BY post_id"
        ).fetchall()
        self.assertEqual([r["post_id"] for r in saved], ["912", "916"])
        self.assertEqual(self.client.get("/api/posts/916").status_code, 200)
        self.assertEqual(self.client.get("/api/posts/912").status_code, 200)
        self.assertEqual(self.confirm(ids, plan["token"]).json, result.json)
        self.assertEqual(self.confirm(["912"], plan["token"]).status_code, 409)
        self.assertEqual(self.client.delete("/api/exclusions/x/914").status_code, 200)
        ingest_page(self.db, {"posts": [{**self.post, "id": "914"}]})
        self.assertEqual(self.confirm(ids, plan["token"]).json, result.json)
        self.assertEqual(self.client.get("/api/posts/914").status_code, 200)

    def test_strict_selection_rejects_bad_payloads_and_incomplete_batches(self):
        ingest_page(self.db, {"posts": [{**self.post, "id": "913", "quoteId": "991"}]})
        for bad in (
            [],
            {},
            {"ids": "912"},
            {"ids": []},
            {"ids": [912]},
            {"ids": ["912", "912"]},
            {"ids": ["912"], "token": str(uuid4())},
            {"ids": ["912"], "author": "999"},
            {"ids": list(map(str, range(101)))},
        ):
            self.assertEqual(
                self.client.post(self.url + "/preview", json=bad).status_code, 400
            )
        for missing in ("991", "992"):
            self.assertEqual(
                self.client.post(
                    self.url + "/preview", json={"ids": ["912", missing]}
                ).status_code,
                409,
            )
        plan = self.preview(["912", "913"])
        self.assertEqual(
            self.client.post(self.url + "/confirm", json=plan).status_code, 400
        )
        self.assertEqual(
            self.client.post(self.url + "/confirm", json={"ids": ["912"]}).status_code,
            400,
        )
        self.assertEqual(self.confirm(["912"], plan["token"]).status_code, 409)
        self.assertEqual(self.confirm(["912", "913"], str(uuid4())).status_code, 409)
        self.db.execute(
            "UPDATE selection_cleanup_previews SET expires_at=now()-interval '1 second'"
        )
        self.assertEqual(self.confirm(["912", "913"], plan["token"]).status_code, 409)
        self.assertFalse((journal_dir() / "912").exists())

    def test_scope_cannot_be_reused_as_an_author_or_legacy_operation(self):
        old = self.client.post(self.author_url + "/preview", json={"ids": ["912"]}).json
        plan = self.preview(["912"])
        self.assertEqual(self.confirm(["912"], old["token"]).status_code, 409)
        payload = {"ids": ["912"], "token": plan["token"]}
        self.assertEqual(
            self.client.post(self.author_url + "/confirm", json=payload).status_code,
            409,
        )
        self.assertEqual(
            self.client.post(
                "/api/posts/batch-delete",
                json={"post_ids": ["912"], "request_id": plan["token"]},
            ).status_code,
            400,
        )
        self.assertEqual(
            self.client.delete(
                "/api/posts/912", headers={"Idempotency-Key": plan["token"]}
            ).status_code,
            400,
        )
        self.assertFalse((journal_dir() / "912").exists())
        self.assertEqual(self.client.get("/api/posts/912").status_code, 200)

    def test_change_to_one_post_invalidates_the_entire_preview(self):
        ids = ["912", "913"]
        ingest_page(
            self.db, {"posts": [{**self.with_media("913"), "author": self.other}]}
        )
        plan = self.preview(ids)
        self.db.execute(
            "UPDATE media_variants SET state='unavailable' WHERE variant_id=%s",
            (self.variant("913"),),
        )
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        self.db.execute("UPDATE posts SET author_user_id='999' WHERE post_id='913'")
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        ingest_page(self.db, {"posts": [{**self.post, "text": "changed text"}]})
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        self.client.put("/api/posts/912/marks", json={"liked": True})
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        plan = self.preview(ids)
        export = uuid4()
        self.db.execute(
            """WITH pending AS (
                INSERT INTO jobs(job_type,dedupe_key) VALUES ('export','cleanup') RETURNING job_id
            ) INSERT INTO reading_exports(export_id,account_id,job_id)
              SELECT %s,'999',job_id FROM pending""",
            (export,),
        )
        self.db.execute("INSERT INTO reading_export_posts VALUES (%s,'912')", (export,))
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 409)
        self.assertFalse((journal_dir() / "912").exists())
        plan = self.preview(ids)
        self.assertEqual(plan["affectedExports"], 1)
        self.assertEqual(self.confirm(ids, plan["token"]).status_code, 200)
        self.assertIsNotNone(
            self.db.execute(
                "SELECT revoked_at FROM reading_exports WHERE export_id=%s", (export,)
            ).fetchone()["revoked_at"]
        )

    def test_author_list_includes_archived_originals_without_own_events(self):
        own = {**self.post, "author": self.other}
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **own,
                        "id": "901",
                        "kind": "repost",
                        "owner": self.post["author"],
                        "text": "reposted only",
                    },
                    {
                        **own,
                        "id": "903",
                        "kind": "reply",
                        "replyTo": "912",
                        "text": "reply with no event",
                    },
                    {**own, "id": "905", "quoteId": "912", "_context": True},
                    {**self.post, "id": "906", "kind": "repost", "owner": self.other},
                    *[{**own, "id": str(1000 + n)} for n in range(40)],
                ]
            },
        )
        self.db.execute("DELETE FROM timeline_events WHERE displayed_post_id='903'")
        url = self.url + "/authors/777"
        first = self.client.get(url)
        self.assertEqual(first.status_code, 200)
        first = first.json
        self.assertEqual(first["total"], 43)
        second = self.client.get(url + "?cursor=" + first["nextCursor"]).json
        self.assertIsNone(second["nextCursor"])
        rows = first["posts"] + second["posts"]
        self.assertEqual(len({p["id"] for p in rows}), 43)
        self.assertTrue(all(p["author"]["id"] == "777" for p in rows))
        self.assertEqual(
            self.client.get(url + "?q=reposted&kind=original").json["posts"][0]["id"],
            "901",
        )
        self.assertEqual(
            self.client.get(url + "?kind=reply").json["posts"][0]["id"], "903"
        )
        self.assertEqual(
            self.client.get(url + "?kind=quote").json["posts"][0]["id"], "905"
        )
        self.assertEqual(self.client.get(url + "?cursor=no").status_code, 400)
        self.assertEqual(self.client.get(url + "?kind=no").status_code, 400)
        self.assertEqual(self.client.get("/api/accounts/777/cleanup").json["total"], 41)

    def test_hundred_selected_ids_can_be_confirmed(self):
        ids = [str(3000 + n) for n in range(100)]
        ingest_page(self.db, {"posts": [{**self.post, "id": pid} for pid in ids]})
        plan = self.preview(ids)
        self.assertEqual(self.confirm(ids, plan["token"]).json["excluded"], ids)
        self.assertEqual(self.client.get("/api/posts/912").status_code, 200)

    def test_changed_shared_media_requires_a_new_preview_and_reclaims_the_last_copy(
        self,
    ):
        ingest_page(
            self.db,
            {
                "posts": [
                    self.with_media("913"),
                    {**self.with_media("914"), "author": self.other},
                ]
            },
        )
        a, b = self.variant("913"), self.variant("914")
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "duplicate.png"
            Image.new("RGB", (11, 12)).save(file)
            rid = publish_file(self.db, a, file)
            first = self.preview(["913"])
            self.assertEqual(first["reclaimableBytes"], file.stat().st_size)
            self.assertEqual(publish_file(self.db, b, file), rid)
            self.assertEqual(self.confirm(["913"], first["token"]).status_code, 409)
            both = self.preview(["913", "914"])
            self.assertEqual(
                (both["sharedObjects"], both["reclaimableObjects"]), (0, 1)
            )
            one = self.preview(["913"])
            self.assertEqual((one["sharedObjects"], one["reclaimableBytes"]), (1, 0))
            self.assertEqual(self.confirm(["913"], one["token"]).json["cleanup"], {})
            self.assertEqual(readable(self.db, b)["replica_id"], rid)
            self.assertEqual(
                self.confirm(["913", "914"], both["token"]).status_code, 409
            )
            self.assertFalse((journal_dir() / "914").exists())
            last = self.preview(["914"])
            self.assertEqual(
                self.confirm(["914"], last["token"]).json["cleanup"], {"ready": 1}
            )

    def test_new_routes_preserve_same_origin_and_archive_password_checks(self):
        body = {"ids": ["912"]}
        self.assertEqual(
            self.client.post(
                self.url + "/preview",
                json=body,
                headers={"Origin": "https://outside.example"},
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.post(self.url + "/preview", data="ids=912").status_code, 415
        )
        with patch.dict("os.environ", {"ARCHIVE_PASSWORD": "synthetic"}):
            self.assertEqual(
                self.client.get(self.url + "/authors/999").status_code, 401
            )
            self.assertEqual(
                self.client.post(self.url + "/preview", json=body).status_code, 401
            )
            self.assertEqual(
                self.client.post(self.url + "/confirm", json=body).status_code, 401
            )

    def test_proof_expiring_while_selection_is_checked_cannot_delete(self):
        from worker import cleanup

        plan = self.preview(["912"])
        snapshot = cleanup._selection_snapshot

        def expire(db, ids):
            result = snapshot(db, ids)
            db.execute(
                "UPDATE selection_cleanup_previews SET expires_at=clock_timestamp()-interval '1 second'"
            )
            return result

        with patch("worker.cleanup._selection_snapshot", side_effect=expire):
            self.assertEqual(self.confirm(["912"], plan["token"]).status_code, 409)
        self.assertFalse((journal_dir() / "912").exists())

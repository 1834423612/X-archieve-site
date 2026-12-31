import os
from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker import api
from worker.database import connect
from worker.ingest import ingest_page


class Membership(TestCase):
    def test_reused_status_adds_an_explicit_author_without_expanding_member_access(
        self,
    ):
        def authors():
            return [r["id"] for r in self.client.get("/api/accounts").json["accounts"]]

        self.use("boss")
        # 7083 was archived only as quoted context.
        self.assertEqual(authors(), ["88"])
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('89','omega')"
        )
        for name in ("boss", "alice"):
            self.use(name, canCapturePost=True)
            result = self.submit("https://x.com/omega/status/7083").json
            self.assertEqual((result["linked"], result["queued"]), (1, 0))
        self.assertIsNone(
            self.db.execute("SELECT 1 FROM jobs WHERE job_type='status'").fetchone()
        )
        self.assertEqual(authors(), [])
        self.assertEqual(self.client.get("/api/posts/7083").status_code, 404)
        self.use("bob")
        self.assertEqual(authors(), [])
        self.use("boss")
        self.assertCountEqual(authors(), ["88", "89"])
        self.assertEqual(self.client.get("/api/status").json["accounts"], 2)
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('7083')")
        self.assertEqual(authors(), ["88"])

    def test_exclusion_only_fails_the_post_with_the_same_number_as_a_handle(self):
        self.use("alice", canCaptureAccount=True, canCapturePost=True)
        result = self.submit("@1764\nhttps://x.com/alpha/status/1764")
        self.assertEqual(result.status_code, 202)
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('1764')")
        items = self.client.get("/api/mine").json["items"]
        self.assertEqual(
            {r["kind"]: r["state"] for r in items},
            {"handle": "pending", "status": "failed"},
        )

    def test_unresolved_target_state_tracks_shared_failures_and_recovery(self):
        for name in ("alice", "bob"):
            self.use(name, canCaptureAccount=True)
            self.assertEqual(self.submit("fresh\nalpha").status_code, 202)
        for state, expected in (
            ("paused", "failed"),
            ("dead_letter", "failed"),
            ("disabled", "failed"),
            ("ready", "pending"),
            ("syncing", "pending"),
        ):
            self.db.execute("UPDATE targets SET state=%s", (state,))
            for name in ("alice", "bob"):
                with self.subTest(name=name, state=state):
                    self.use(name)
                    items = self.client.get("/api/mine").json["items"]
                    self.assertEqual(
                        {r["target"]: r["state"] for r in items},
                        {"fresh": expected, "alpha": "linked"},
                    )

    def test_declined_submission_must_take_a_new_pending_slot(self):
        url = "/api/personal/bindings"

        def apply(handle):
            return self.client.post(url, json={"handle": handle})

        first_id = apply("alpha").json["items"][0]["id"]
        self.use("boss")
        self.assertEqual(
            self.client.post(url, json={"id": first_id, "approve": False}).status_code,
            200,
        )
        self.use("alice")
        for i in range(5):
            self.assertEqual(apply(f"new{i}").status_code, 200)
        self.assertEqual(apply("new0").status_code, 200)
        self.assertEqual(apply("alpha").status_code, 400)
        rows = self.client.get(url).json["items"]
        self.assertEqual(sum(r["state"] == "pending" for r in rows), 5)
        self.assertEqual({r["id"]: r["state"] for r in rows}[first_id], "declined")

    def test_protected_grant_is_separate_and_revocable_for_existing_links(self):
        self.use("alice", canCaptureAccount=True)
        self.assertEqual(self.submit("alpha").status_code, 202)
        self.db.execute(
            "INSERT INTO protected_authors(user_id,handle) VALUES ('88','alpha')"
        )
        binding = self.client.post("/api/personal/bindings", json={"handle": "alpha"})
        self.assertEqual(binding.json["items"][0]["availability"], "restricted")
        self.assertIsNone(binding.json["items"][0]["uid"])
        self.assertEqual(
            self.client.get("/api/mine").json["items"][0]["state"], "restricted"
        )
        self.assertEqual(self.client.get("/api/accounts/88").status_code, 404)
        self.assertEqual(self.client.get("/api/feed").json["total"], 0)
        self.assertEqual(
            self.client.get(f"/api/media-status?ids={self.vid}").json["media"], []
        )
        self.db.execute(
            "UPDATE site_users SET can_view_protected=true WHERE username='alice'"
        )
        self.assertEqual(self.client.get("/api/feed").json["total"], 2)
        self.db.execute(
            "UPDATE site_users SET can_view_protected=false WHERE username='alice'"
        )
        self.assertEqual(self.client.get("/api/posts/7081").status_code, 404)

    def test_binding_approval_is_narrow_and_does_not_grant_queue_access(self):
        url = "/api/personal/bindings"
        item = self.client.post(url, json={"handle": "https://x.com/Alpha"})
        self.assertEqual(item.status_code, 200)
        request_id = item.json["items"][0]["id"]
        self.assertEqual(self.client.get("/api/feed").json["total"], 0)
        self.use("bob")
        self.assertEqual(self.client.get(url).json["items"], [])
        self.assertEqual(
            self.client.post(url, json={"id": request_id, "approve": True}).status_code,
            403,
        )
        self.use("boss")
        self.assertEqual(self.client.get(url).json["requests"][0]["username"], "alice")
        self.assertEqual(
            self.client.post(url, json={"id": request_id, "approve": True}).status_code,
            200,
        )
        self.assertEqual(
            self.client.post(url, json={"id": request_id, "approve": True}).status_code,
            409,
        )
        self.use("alice")
        self.assertEqual(self.client.get("/api/feed").json["total"], 2)
        self.assertEqual(self.submit("omega").status_code, 403)
        self.use("bob", canCaptureAccount=True)
        item = self.client.post(url, json={"handle": "@alpha"})
        self.assertEqual(item.json["items"][0]["state"], "approved")
        self.assertEqual(self.client.get("/api/feed").json["total"], 2)

    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_PASSWORD="")
        )
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.identity = self.enterContext(patch("worker.site_auth.current_user"))
        self.client = api.app.test_client()
        self.members = {}
        for name in ("alice", "bob", "boss"):
            uid = self.db.execute(
                "INSERT INTO site_users(username,password_hash) VALUES (%s,'test-only') RETURNING id",
                (name,),
            ).fetchone()["id"]
            self.members[name] = {
                "id": uid,
                "username": name,
                "role": "admin" if name == "boss" else "user",
                "canCaptureAccount": False,
                "canCapturePost": False,
                "canDeletePost": False,
                "canDeleteMedia": False,
            }
        self.use("alice")
        self.posts = [
            {
                "id": "7081",
                "text": "blue sky",
                "author": {"id": "88", "name": "Alpha", "handle": "alpha"},
                "createdAt": "2025-01-01T01:02:00Z",
                "quoteId": "7083",
                "media": [
                    {"kind": "image", "url": "https://pbs.twimg.com/media/photo.jpg"}
                ],
            },
            {
                "id": "7082",
                "text": "same author",
                "author": {"id": "88", "handle": "alpha"},
                "createdAt": "2025-01-02T01:02:00Z",
            },
            {
                "id": "7083",
                "text": "secret",
                "author": {"id": "89", "handle": "omega"},
                "createdAt": "2025-01-03T01:02:00Z",
            },
        ]
        ingest_page(self.db, {"posts": self.posts})
        self.db.execute(
            "INSERT INTO targets(handle,user_id,source) VALUES ('alpha','88','fxembed')"
        )
        self.db.execute("UPDATE marks SET liked=true")
        self.vid = self.db.execute(
            "SELECT variant_id FROM media_variants LIMIT 1"
        ).fetchone()["variant_id"]

    def use(self, name, **grants):
        self.db.execute("RESET search_path")
        self.identity.return_value = (
            dict(self.members[name], **grants) if name else None
        )

    def submit(self, text):
        return self.client.post("/api/crawl", json={"text": text})

    def test_member_preview_and_shared_strategy_permissions(self):
        self.assertEqual(self.client.post("/api/crawl/preview", json={"text": "@alpha"}).status_code, 403)
        self.members["alice"]["canCaptureAccount"] = True
        self.use("alice")
        self.assertEqual(self.client.post("/api/targets/alpha/policy", json={"strategy": {}}).status_code, 403)

    def test_home_grants_cannot_expose_other_accounts_or_an_unlinked_sibling(self):
        self.use("alice", canCapturePost=True)
        self.assertEqual(self.submit("https://x.com/alpha/status/7082").json["linked"], 1)
        self.use("bob")
        self.assertEqual(self.client.get("/api/feed?home=1").json["total"], 0)
        self.use("alice")
        page = self.client.get("/api/feed?home=1&limit=1").json
        self.assertEqual(page["total"], 1)
        self.assertEqual([p["id"] for p in page["posts"]], ["7082"])
        self.assertIsNone(page["nextCursor"])
        self.db.execute("DELETE FROM xarchive.site_links WHERE target='7082'")
        self.assertEqual(self.client.get("/api/feed?home=1&countOnly=1").json, {"total": 0})
        self.assertEqual(self.client.get("/api/feed?home=1&includeTotal=0").json["posts"], [])

    def test_folded_reply_pages_must_recheck_root_and_every_edge_grant(self):
        ingest_page(self.db, {"posts": [
            {"id": "7084", "author": self.posts[0]["author"], "text": "folded", "kind": "reply", "replyTo": "7082"},
            {"id": "7085", "author": self.posts[2]["author"], "text": "foreign", "kind": "reply", "replyTo": "7082"},
        ]})
        self.db.execute("""INSERT INTO reply_labels(post_id,parent_id,label,evidence) VALUES
            ('7084','7082','probable_spam','prompt'),('7085','7082','probable_spam','item')""")
        self.use("alice", canCaptureAccount=True)
        self.assertEqual(self.submit("@alpha").json["linked"], 1)
        endpoint = "/api/posts/7082"
        page = self.client.get(endpoint).json
        self.assertEqual(page["foldedReplyCount"], 1)
        query = {"replyCursor": page["foldedReplyCursor"]}
        rows = self.client.get(endpoint, query_string=query).json["replies"]
        self.assertEqual([p["id"] for p in rows], ["7084"])
        self.use("bob")
        self.assertEqual(self.client.get(endpoint, query_string=query).status_code, 404)
        self.use("alice")
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('88','alpha')")
        self.assertEqual(self.client.get(endpoint, query_string=query).status_code, 404)

    def test_owner_pages_keep_grant_scope_for_pin_and_handle_after_revocation(self):
        self.db.execute("INSERT INTO profile_pins(user_id,post_id) VALUES ('88','7081')")
        self.use("alice", canCapturePost=True)
        self.assertEqual(self.submit("https://x.com/alpha/status/7082").json["linked"], 1)
        for key in ("88", "@ALPHA"):
            self.assertEqual(self.client.get("/api/accounts/" + key).json["account"]["count"], 1)
            page = self.client.get(f"/api/feed?owner={key}&kind=original&limit=1").json
            self.assertEqual((page["total"], page["posts"][0]["id"]), (1, "7082"))
            self.assertNotIn("pinned", page["posts"][0])
            head = self.client.get("/api/feed", query_string={
                "owner": key, "kind": "original", "limit": 1, "checkHead": page["posts"][0]["eventId"],
            })
            self.assertEqual(head.json, {"unchanged": True})
            self.assertIsNone(page["nextCursor"])
        self.use("bob", canCaptureAccount=True)
        self.assertEqual(self.submit("@alpha").json["linked"], 1)
        args = {"owner": "@alpha", "kind": "original", "limit": "1"}
        first = self.client.get("/api/feed", query_string=args).json
        self.assertEqual(first["total"], 2)
        self.assertTrue(first["posts"][0]["pinned"])
        args.update(cursor=first["nextCursor"], includeTotal="0")
        second = self.client.get("/api/feed", query_string=args).json
        self.assertEqual([p["id"] for p in second["posts"]], ["7082"])
        self.db.execute("INSERT INTO xarchive.protected_authors(user_id,handle) VALUES ('88','alpha')")
        self.assertEqual(self.client.get("/api/accounts/@alpha").status_code, 404)
        self.assertEqual(self.client.get("/api/feed", query_string=args).json["posts"], [])
        self.assertEqual(self.client.get("/api/feed?kind=original&owner=88").json["total"], 0)

    def test_reply_pairs_require_both_grants_on_every_read(self):
        ingest_page(self.db, {"posts": [
            {"id": "7086", "author": {"id": "88", "handle": "alpha"}, "kind": "reply",
             "text": "in reply", "replyTo": "7083"},
        ]})
        uid = self.members["alice"]["id"]
        self.db.execute("""INSERT INTO site_links(owner_id,kind,target,x_uid)
            VALUES (%s,'handle','alpha','88'),(%s,'handle','omega','89')""", (uid, uid))
        url = "/api/feed?owner=88&kind=reply&includeParents=1"
        self.assertEqual(self.client.get(url).json["parents"]["7083"]["author"]["id"], "89")
        self.db.execute("DELETE FROM xarchive.site_links WHERE x_uid='89'")
        page = self.client.get(url).json
        self.assertEqual(page["parents"], {})
        self.assertIsNone(page["posts"][0]["replyTo"])

    def test_member_owner_queries_limit_the_working_set_without_losing_related_grants(self):
        from worker import membership, reader, scoped_reads

        ingest_page(self.db, {"posts": [
            {"id": "7084", "author": {"id": "90", "handle": "delta"}, "text": "shared",
             "owner": {"id": "88", "handle": "alpha"}, "kind": "repost", "eventId": "7085"},
            {"id": "7086", "author": {"id": "88", "handle": "alpha"}, "text": "in reply", "replyTo": "7083"},
            {"id": "7087", "author": {"id": "89", "handle": "omega"}, "text": "unrelated"},
        ]})
        self.db.execute("""INSERT INTO site_links(owner_id,kind,target,x_uid)
            VALUES (%s,'handle','alpha','88'),(%s,'handle','omega','89')""", (self.members["alice"]["id"],) * 2)
        membership.scope(self.db, self.members["alice"])
        entire = scoped_reads.Reader(self.db)
        feed = scoped_reads.Reader(self.db, owner="88")
        header = scoped_reads.Reader(self.db, owner="90", profile=True)
        self.assertNotIn("7087", {r["post_id"] for r in feed.execute("SELECT post_id FROM posts")})
        self.assertEqual({r["owner_user_id"] for r in feed.execute("SELECT owner_user_id FROM timeline_events")}, {"88"})
        self.assertEqual(reader.accounts(header, "90"), reader.accounts(entire, "90"))
        self.assertIsNotNone(reader.accounts(header, "90"))
        args = {"owner": "88", "limit": "12"}
        rows = reader.feed(feed, args)
        self.assertEqual(rows, reader.feed(entire, args))
        by_id = {p["id"]: p for p in rows["posts"]}
        self.assertEqual(by_id["7081"]["quote"]["author"]["id"], "89")
        self.assertEqual(by_id["7086"]["parentAuthor"]["id"], "89")
        self.assertEqual(by_id["7084"]["author"]["id"], "90")
        self.db.execute("DELETE FROM xarchive.site_links WHERE x_uid='89'")
        limited = reader.feed(feed, args)
        self.assertEqual(limited, reader.feed(entire, args))
        self.assertFalse(any(row.get("quote") or row.get("parentAuthor") for row in limited["posts"]))
        self.db.execute("DELETE FROM xarchive.site_links WHERE x_uid='88'")
        self.assertIsNone(reader.accounts(header, "90"))
        self.assertEqual(reader.feed(feed, args)["posts"], [])

    def test_default_deny_and_capture_permissions(self):
        self.use(None)
        self.assertEqual(self.client.get("/api/feed").status_code, 401)
        self.assertEqual(self.client.get(f"/api/media/{self.vid}").status_code, 401)
        self.use("alice")
        for path in ("crawl", "storage", "private-fx/session", "organize", "exports"):
            self.assertIn(self.client.get("/api/" + path).status_code, (403, 404))
        self.assertEqual(self.submit("alpha").status_code, 403)
        self.use("alice", canCaptureAccount=True)
        self.assertEqual(
            self.submit("@alpha\nhttps://x.com/i/status/7081").status_code, 403
        )
        self.assertEqual(self.client.get("/api/mine").json["items"], [])
        self.assertEqual(
            self.client.post(
                "/api/crawl", json={"text": "alpha", "refresh": True}
            ).status_code,
            403,
        )
        self.assertEqual(self.client.get("/api/status").json["posts"], 0)

    def test_signed_r2_preview_checks_scope_even_when_the_link_is_cached(self):
        from worker import media

        with patch.dict(os.environ, ARCHIVE_STORAGE="r2", R2_BUCKET="private", R2_ACCOUNT_ID="a"*32,
                        R2_ACCESS_KEY_ID="b"*32, R2_SECRET_ACCESS_KEY="c"*64):
            replica, _ = media.plan_upload(self.db, self.vid, "a"*64, 43, "image/png")
            media.finish_upload(self.db, self.vid, replica)
            path = f"/api/media/{self.vid}?signed=1"
            self.use("alice", canCapturePost=True, canDeleteMedia=True)
            self.submit("https://x.com/alpha/status/7081")
            result = self.client.get(path)
            self.assertEqual(result.status_code, 307)
            self.assertIn("r2.cloudflarestorage.com", result.location)
            self.use("bob")
            self.assertEqual(self.client.get(path).status_code, 404)
            self.use("alice", canDeleteMedia=True)
            self.assertEqual(self.client.delete(f"/api/media/{self.vid}").status_code, 200)
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_reuse_acl_search_marks_and_media(self):
        self.use("alice", canCapturePost=True)
        link = self.submit("https://x.com/alpha/status/7081")
        self.assertEqual((link.json["linked"], link.json["queued"]), (1, 0))
        item = self.client.get("/api/mine").json["items"][0]
        self.assertEqual(item["author"]["id"], "88")
        self.assertEqual(self.client.get("/api/feed").json["total"], 1)
        self.assertEqual(self.client.get("/api/feed?q=secret").json["total"], 0)
        self.assertEqual(
            self.client.get("/api/accounts/88").json["account"]["count"], 1
        )
        self.assertEqual(self.client.get("/api/accounts/89").status_code, 404)
        self.assertEqual(self.client.get("/api/posts/7082").status_code, 404)
        self.assertIsNone(self.client.get("/api/posts/7081").json["quote"])
        self.assertFalse(self.client.get("/api/feed").json["posts"][0]["liked"])
        self.assertEqual(
            self.client.put("/api/posts/7081/marks", json={"liked": True}).status_code,
            200,
        )
        self.assertEqual(self.client.delete("/api/posts/7081").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/media/{self.vid}").status_code, 403)
        self.use("bob", canCaptureAccount=True)
        self.assertEqual(self.client.get("/api/accounts").json["accounts"], [])
        self.assertEqual(
            self.client.get(f"/api/media-status?ids={self.vid}").json["media"], []
        )
        self.assertEqual(
            self.client.put("/api/posts/7081/marks", json={"liked": True}).status_code,
            404,
        )
        self.assertEqual(self.submit("@ALPHA").json["linked"], 1)
        self.assertEqual(self.client.get("/api/feed").json["total"], 2)
        self.assertEqual(self.client.get("/api/feed?collection=liked").json["total"], 0)
        self.assertEqual(
            len(self.client.get(f"/api/media-status?ids={self.vid}").json["media"]), 1
        )
        self.use("alice", canDeleteMedia=True, canDeletePost=True)
        self.assertEqual(self.client.delete(f"/api/media/{self.vid}").status_code, 200)
        self.assertEqual(self.client.get("/api/posts/7081").json["post"]["media"], [])
        self.assertEqual(self.client.delete("/api/posts/7081").status_code, 200)
        self.assertEqual(self.client.get("/api/feed").json["total"], 0)
        self.use("bob")
        self.assertEqual(
            len(self.client.get("/api/posts/7081").json["post"]["media"]), 1
        )
        self.use("boss")
        self.assertEqual(self.client.get("/api/feed").json["total"], 3)

    def test_single_job_shared_by_two_accounts(self):
        for index, name in enumerate(("alice", "bob")):
            self.use(name, canCaptureAccount=True, canCapturePost=True)
            result = self.submit("@fresh\nhttps://x.com/whatever/status/873")
            self.assertEqual(result.status_code, 202)
            self.assertEqual(result.json["linked"], index * 2)
            self.assertEqual(len(self.client.get("/api/mine").json["items"]), 2)
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) n FROM jobs WHERE job_type='status'"
            ).fetchone()["n"],
            1,
        )
        self.db.execute("UPDATE targets SET user_id='89' WHERE handle='fresh'")
        self.assertEqual(self.client.get("/api/feed").json["total"], 1)

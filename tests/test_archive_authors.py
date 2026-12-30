import unittest
from contextlib import nullcontext
from unittest.mock import patch

from worker import ingest, reader
from worker.api import app
from worker.database import connect

PROFILE = {
    "id": "500",
    "screen_name": "Writer",
    "name": "The writer",
    "description": "Archive me",
    "avatar_url": "https://pbs.twimg.com/profile_images/main.jpg",
    "banner_url": "https://pbs.twimg.com/profile_banners/500/123",
}


class ProfileFieldsTest(unittest.TestCase):
    def test_only_verified_public_fields_with_allowed_media(self):
        author = ingest.profile_author("writer", {**PROFILE, "other": "discard"})
        self.assertEqual(
            author,
            {
                "id": "500",
                "handle": "Writer",
                "name": "The writer",
                "bio": "Archive me",
                "avatar": PROFILE["avatar_url"],
                "banner": PROFILE["banner_url"],
            },
        )
        for change in (
            {"screen_name": "unrelated"},
            {"protected": True},
            {"is_recommended": True},
            {"id": "not-a-number"},
        ):
            with self.assertRaises(ValueError):
                ingest.profile_author("writer", {**PROFILE, **change})
        invalid = {**PROFILE, "avatar_url": "https://example.org/untrusted.jpg"}
        self.assertIsNone(ingest.profile_author("writer", invalid)["avatar"])


class ArchiveAuthorsTest(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch("worker.api.connect", return_value=nullcontext(self.db)))
        self.client = app.test_client()

    def test_compact_status_does_not_send_the_entire_directory_for_profile_controls(self):
        author = {"id": "88", "handle": "Renamed"}
        ingest.ingest_page(self.db, {"posts": [{"id": "6789", "author": author}]})
        self.db.execute("""INSERT INTO targets(handle,user_id,source) VALUES
            ('aaa',NULL,'fxembed'),('bbb',NULL,'fxembed'),('ccc',NULL,'fxembed'),('writer','88','fxembed')""")
        with patch.object(self.db, "execute", wraps=self.db.execute) as query:
            data = self.client.get("/api/status?summary=target&owner=88").json
            self.assertEqual(set(data), {"targets"})
            self.assertEqual([r["handle"] for r in data["targets"]], ["writer"])
            self.assertEqual(query.call_count, 1)
            self.assertNotIn("media_slot_completion", query.call_args[0][0])
        self.assertEqual(self.client.get("/api/status?summary=target&owner=999").json, {"targets": []})
        self.assertEqual(self.client.get("/api/status?summary=target&owner=alpha").status_code, 400)
        self.db.execute("UPDATE targets SET handle='renamed',user_id=NULL WHERE handle='writer'")
        self.assertEqual(self.client.get("/api/status?summary=target&owner=88").json["targets"][0]["handle"], "renamed")
        full = self.client.get("/api/status?summary=1").json
        panel = self.client.get("/api/status?summary=sidebar").json
        self.assertEqual(panel["targets"], full["targets"][:3])
        self.assertEqual(panel["targetCount"], len(full["targets"]))
        for field in ("pending", "posts", "accounts", "discoveredMedia", "verifiedMedia"):
            self.assertEqual(panel[field], full[field])

    def test_queue_before_and_after_profile_without_any_posts(self):
        self.client.post("/api/crawl", json={"text": "@writer"})
        ingest.queue(self.db, "timeline", "initial", {"handle": "writer", "source": "fxembed"})
        queued = self.client.get("/api/crawl").json
        pending = {"id": None, "handle": "writer", "name": "@writer", "avatar": None}
        self.assertEqual(queued["jobs"][0]["author"], pending)
        self.assertEqual(queued["targets"][0]["author"], pending)
        account = self.client.get("/api/accounts").json["accounts"][0]
        self.assertIsNone(account["id"])
        self.assertEqual(account["count"], 0)
        self.assertTrue(account["isTarget"])
        ingest.save_public_profile(self.db, "writer", PROFILE)
        expected = {"id": "500", "handle": "Writer", "name": "The writer", "avatar": None}
        resolved = self.client.get("/api/crawl").json
        self.assertEqual(resolved["jobs"][0]["author"], expected)
        self.assertEqual(resolved["targets"][0]["author"], expected)
        self.assertEqual(self.client.get("/api/status").json["targets"][0]["author"], expected)
        self.assertEqual(reader.accounts(self.db, "500")["bio"], "Archive me")
        with self.assertRaises(ValueError):
            ingest.save_public_profile(self.db, "writer", {**PROFILE, "id": "501"})
        self.assertIsNone(reader.accounts(self.db, "501"))
        tasks = self.db.execute(
            """SELECT role,priority FROM jobs j JOIN media_variants v ON v.variant_id=j.media_variant_id
               JOIN media_slots s USING(slot_id) ORDER BY priority"""
        ).fetchall()
        self.assertEqual([j["role"] for j in tasks], ["avatar", "banner"])
        self.assertLess(tasks[0]["priority"], tasks[1]["priority"])
        self.assertLess(tasks[1]["priority"], 100)

    def test_promote_only_legacy_default_ready_profile_jobs_for_explicit_subject(self):
        # Simulate a pre-upgrade reply whose profile is already in a long queue.
        author = ingest.profile_author("writer", PROFILE)
        post = {
            "id": "123",
            "author": author,
            "kind": "reply",
            "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/post.jpg"}],
        }
        page = {"posts": [post]}
        ingest.ingest_page(self.db, page, "fxembed")
        self.db.execute("UPDATE jobs SET priority=100")

        def tasks():
            return {
                r["role"]: (r["job_id"], r["priority"], r["state"])
                for r in self.db.execute(
                    """SELECT role,job_id,priority,j.state FROM jobs j
                       JOIN media_variants v ON v.variant_id=j.media_variant_id
                       JOIN media_slots s USING(slot_id)"""
                )
            }

        original = tasks()
        ingest.ingest_page(self.db, page, "fxembed", profile_ids=set())
        self.assertEqual(tasks(), original)
        self.client.post("/api/crawl", json={"text": "@writer"})
        ingest.save_public_profile(self.db, "writer", PROFILE)
        self.assertEqual(
            tasks(),
            {
                "avatar": (original["avatar"][0], 5, "ready"),
                "banner": (original["banner"][0], 10, "ready"),
                "attachment": original["attachment"],
            },
        )
        self.db.execute("UPDATE jobs SET priority=100")
        ingest.ingest_page(self.db, page, "fxembed", profile_ids={"500"})
        self.assertEqual(tasks()["avatar"][1], 5)
        self.db.execute(
            "UPDATE jobs SET priority=100,state='paused' WHERE job_id=%s",
            (original["avatar"][0],),
        )
        self.db.execute("UPDATE jobs SET priority=1 WHERE job_id=%s", (original["banner"][0],))
        preserved = tasks()
        ingest.save_public_profile(self.db, "writer", PROFILE)
        self.assertEqual(tasks(), preserved)

    def test_reimporting_the_same_quote_does_not_promote_its_author(self):
        root = {"id": "701", "author": {"id": "71", "handle": "writer"}, "quoteId": "702"}
        quoted = {"id": "702", "author": {"id": "72", "handle": "guest"}, "text": "Context"}
        for posts in ([root, quoted], [root, quoted], [quoted, root]):
            result = self.client.post("/api/import", json={"posts": posts})
            self.assertEqual(result.json["saved"], 2)
            self.assertEqual([r["id"] for r in reader.accounts(self.db)], ["71"])
            self.assertEqual(self.client.get("/api/status").json["accounts"], 1)
        self.assertEqual(reader.detail(self.db, "701")["quote"]["text"], "Context")
        self.client.post("/api/import", json={"posts": [quoted]})
        self.assertEqual({r["id"] for r in reader.accounts(self.db)}, {"71", "72"})

    def test_changed_quote_does_not_hide_explicit_import_in_a_later_batch(self):
        root = {"id": "801", "author": {"id": "81"}, "quoteId": "802"}
        quoted = {"id": "802", "author": {"id": "82"}}
        ingest.ingest_page(self.db, {"posts": [root, quoted]})
        ingest.ingest_page(self.db, {"posts": [{**root, "quoteId": "803"}, quoted]})
        self.assertEqual({r["id"] for r in reader.accounts(self.db)}, {"81", "82"})

    def test_home_does_not_promote_parents_comments_or_automatic_rechecks(self):
        owner = {"id": "20", "handle": "asked"}
        guest = {"id": "21", "handle": "guest"}
        ingest.ingest_page(self.db, {"posts": [
            {"id": "200", "author": owner, "text": "requested post"},
            {"id": "201", "author": owner, "kind": "reply", "replyTo": "211", "text": "response"},
            {"id": "211", "author": guest, "_context": True, "text": "context parent"},
            {"id": "212", "author": guest, "text": "individually requested"},
            {"id": "213", "author": guest, "kind": "reply", "replyTo": "200"},
            {"id": "214", "author": guest, "text": "old context without a marker"},
            {"id": "215", "author": guest, "owner": owner, "kind": "repost", "eventId": "205"},
        ]}, "fxembed", endpoint="fxembed-v2-profile-replies", profile_ids={"20"})
        self.db.execute("INSERT INTO targets(handle,user_id,source,state) VALUES ('asked','20','fxembed','waiting')")
        ingest.queue(self.db, "status", "manual", {"id": "212", "source": "fxembed"})
        ingest.queue(self.db, "status", "automatic", {"id": "211", "source": "fxembed", "replyQueue": True})
        ingest.queue(self.db, "status", "enrich:214", {"id": "214", "source": "fxembed", "mark": "liked"})

        def home(**filters):
            return self.client.get("/api/feed", query_string={"home": "1", **filters}).json

        self.assertEqual({p["id"] for p in home(kind="original")["posts"]}, {"200", "212"})
        self.assertEqual(home(kind="reply", countOnly="1"), {"total": 1})
        page = home(limit="2")
        self.assertEqual(page["total"], 4)
        rest = home(cursor=page["nextCursor"], includeTotal="0")
        self.assertIsNone(rest["nextCursor"])
        self.assertEqual({p["id"] for p in page["posts"] + rest["posts"]}, {"200", "201", "212", "215"})
        head = ",".join(p["eventId"] for p in page["posts"])
        self.assertEqual(home(limit="2", checkHead=head), {"unchanged": True})
        self.assertEqual(reader.feed(self.db, {"owner": "20", "kind": "reply"})["posts"][0]["parentAuthor"]["id"], "21")
        self.assertEqual(reader.detail(self.db, "211")["post"]["text"], "context parent")
        self.assertEqual(reader.feed(self.db, {"q": "context parent"})["total"], 1)
        # Adding the guest later must promote existing records, without refetching.
        self.db.execute("INSERT INTO targets(handle,user_id,source) VALUES ('guest','21','fxembed')")
        self.assertEqual(home(kind="original")["total"], 4)
        self.assertNotIn("unchanged", home(limit="2", checkHead=head))
        self.assertEqual(home()["total"], 7)

    def test_home_totals_exclude_incomplete_events_and_keep_individual_status_grants(self):
        user = {"id": "33", "handle": "contextauthor"}
        ingest.ingest_page(self.db, {"posts": [
            {"id": "300", "author": user, "text": "other context"},
            {"id": "301", "author": user, "text": "saved parent"},
            {"id": "302", "author": user, "text": "hidden"},
            {"id": "301", "author": user, "text": "saved parent",
             "owner": {"id": "35", "handle": "other"}, "kind": "repost", "eventId": "333"},
        ]}, "fxembed", endpoint="fxembed-v2-profile-replies")
        self.db.execute("""WITH u AS (INSERT INTO site_users(username,password_hash)
              VALUES ('member','local') RETURNING id)
            INSERT INTO site_links(owner_id,kind,target) SELECT id,'status','301' FROM u""")
        self.db.execute("UPDATE posts SET selected_version_id=NULL WHERE post_id='302'")
        ingest.queue(self.db, "status", "legacy", {"id": "302", "source": "fxembed"})
        args = {"home": "1", "collection": "all"}
        for order in ("latest", "oldest", "archived"):
            page = reader.feed(self.db, dict(args, sort=order))
            self.assertEqual([p["id"] for p in page["posts"]], ["301"])
            self.assertEqual(page["total"], 1)
        self.assertEqual(reader.feed(self.db, dict(args, countOnly="1")), {"total": 1})
        self.assertEqual(reader.feed(self.db, dict(args, q="other"))["total"], 0)
        self.assertEqual(reader.feed(self.db, dict(args, kind="media"))["total"], 0)
        self.assertEqual(reader.feed(self.db, dict(args, author="contextauthor"))["total"], 1)
        self.assertEqual(reader.feed(self.db, dict(args, since="2050-01-01"))["total"], 0)

    def test_home_keeps_independent_import_but_not_its_quoted_author(self):
        root = {"id": "900", "author": {"id": "90"}, "quoteId": "901"}
        quote = {"id": "901", "author": {"id": "91"}, "text": "context"}
        ingest.ingest_page(self.db, {"posts": [root, quote]})
        page = reader.feed(self.db, {"home": "1"})
        self.assertEqual([p["id"] for p in page["posts"]], ["900"])
        self.assertEqual(page["posts"][0]["quote"]["text"], "context")
        ingest.ingest_page(self.db, {"posts": [quote]})
        self.assertEqual(reader.feed(self.db, {"home": "1"})["total"], 2)

    def test_historical_status_only_lists_its_root_and_exclusion_removes_it(self):
        ingest.queue(self.db, "status", "manual", {"id": "100", "source": "fxembed"})
        ingest.queue(
            self.db, "status", "enrich:102", {"id": "102", "source": "fxembed", "mark": "liked"}
        )
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='status'")
        posts = []
        for pid, uid in (("100", "500"), ("101", "501"), ("102", "502")):
            author = {
                "id": uid,
                "name": "Author " + uid,
                "handle": "user" + uid,
                "bio": "Profile " + uid,
                "avatar": f"https://pbs.twimg.com/profile_images/{uid}.jpg",
                "banner": f"https://pbs.twimg.com/profile_banners/{uid}/123",
            }
            posts.append({"id": pid, "author": author, "text": "Post " + pid})
        posts[0]["quoteId"] = "102"
        posts[1].update(kind="reply", replyTo="100")
        posts[2]["_context"] = True
        ingest.ingest_page(
            self.db,
            {"posts": posts},
            "fxembed",
            endpoint="fxembed-v2-conversation",
            profile_ids={"500"},
        )
        accounts = self.client.get("/api/accounts").json["accounts"]
        self.assertEqual([r["id"] for r in accounts], ["500"])
        self.assertFalse(accounts[0]["isTarget"])
        self.assertEqual(self.client.get("/api/status").json["accounts"], 1)
        self.assertEqual(
            {r["user_id"] for r in self.db.execute("SELECT user_id FROM profile_assets")}, {"500"}
        )
        self.assertIsNone(reader.accounts(self.db, "501")["bio"])
        self.assertEqual(
            reader.detail(self.db, "100")["replies"][0]["author"]["name"], "Author 501"
        )
        self.assertEqual(reader.detail(self.db, "100")["quote"]["text"], "Post 102")
        queue = self.client.get("/api/crawl").json["jobs"]
        root = next(row for row in queue if row["target"] == "100")
        self.assertEqual(root["author"]["id"], "500")
        # If the comment itself is later submitted, its author becomes an explicit root.
        self.client.post("/api/crawl", json={"text": "https://x.com/user501/status/101"})
        self.assertEqual({r["id"] for r in reader.accounts(self.db)}, {"500", "501"})
        ingest.exclude(self.db, "100")
        self.assertEqual([r["id"] for r in reader.accounts(self.db)], ["501"])
        self.assertEqual(self.client.get("/api/status").json["accounts"], 1)

    def test_author_with_multiple_roles_keeps_profile_and_one_membership(self):
        self.client.post("/api/crawl", json={"text": "@writer\nhttps://x.com/writer/status/200"})
        ingest.save_public_profile(self.db, "writer", PROFILE)
        author = {"id": "500", "handle": "Writer", "bio": "A comment bio"}
        ingest.ingest_page(
            self.db, {"posts": [{"id": "200", "author": author}]}, "fxembed", profile_ids=set()
        )
        accounts = reader.accounts(self.db)
        self.assertEqual(len(accounts), 1)
        self.assertEqual((accounts[0]["bio"], accounts[0]["isTarget"]), ("Archive me", True))
        ingest.exclude(self.db, "200")
        self.assertEqual([r["id"] for r in reader.accounts(self.db)], ["500"])

    def test_context_handle_cannot_resolve_pending_target_or_replace_historical_owner(self):
        ingest.ingest_page(
            self.db,
            {
                "posts": [
                    {"id": "900", "author": {"id": "90", "handle": "archived"}},
                    {"id": "901", "author": {"id": "91", "handle": "writer"}, "_context": True},
                ]
            },
            "fxembed",
        )
        ingest.queue(
            self.db,
            "window",
            "old",
            {"source": "twitterapi", "handle": "archived", "userId": "90"},
        )
        self.db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='window'")
        self.client.post("/api/crawl", json={"text": "@writer"})
        rows = self.client.get("/api/accounts").json["accounts"]
        self.assertEqual(
            [(r["id"], r["handle"], r["isTarget"]) for r in rows],
            [("90", "archived", False), (None, "writer", True)],
        )
        dashboard = self.client.get("/api/crawl").json
        authors = {job["target"]: job["author"]["id"] for job in dashboard["jobs"]}
        self.assertEqual(authors["archived"], "90")
        self.assertIsNone(authors["writer"])
        self.assertIsNone(dashboard["targets"][0]["author"]["id"])

    def test_anchor_replaces_failed_lookup_without_reusing_backlog(self):
        self.db.execute(
            "INSERT INTO targets(handle,source,state) VALUES ('writer','fxembed','paused')"
        )
        payload = {"source": "fxembed", "handle": "writer", "anchorUserId": "444"}
        ingest.queue(self.db, "timeline", "head", payload)
        ingest.queue(
            self.db, "timeline", "tail", {**payload, "backlog": True, "recoveryRoute": "media"}
        )
        self.db.execute("UPDATE jobs SET state='paused',last_error_code='timeline_owner_mismatch'")
        result = self.client.post("/api/crawl", json={"text": "@writer", "anchorPostId": "201"})
        self.assertEqual(result.json["queued"], 1)
        head, tail = self.db.execute("SELECT payload,state FROM jobs ORDER BY job_id").fetchall()
        self.assertEqual((head["state"], head["payload"]["anchorPostId"]), ("ready", "201"))
        self.assertNotIn("anchorUserId", head["payload"])
        self.assertEqual((tail["state"], tail["payload"]["anchorUserId"]), ("paused", "444"))
        self.assertEqual(
            self.client.get("/api/crawl?filter=paused").json["jobs"][0]["recoveryRoute"], "media"
        )

    def test_manual_pause_invalidates_both_head_and_backlog_leases(self):
        self.db.execute(
            "INSERT INTO targets(handle,source,state) VALUES ('writer','fxembed','syncing')"
        )
        for key in ("head", "tail"):
            ingest.queue(
                self.db,
                "timeline",
                key,
                {"source": "fxembed", "handle": "writer", "backlog": key == "tail"},
            )
        self.db.execute(
            "UPDATE jobs SET state='leased',lease_owner='test',lease_until=now()+interval '5 minutes'"
        )
        self.assertEqual(self.client.post("/api/targets/writer/pause", json={}).status_code, 200)
        self.assertEqual(
            self.db.execute("SELECT state,lease_owner FROM jobs ORDER BY job_id").fetchall(),
            [{"state": "paused", "lease_owner": None}] * 2,
        )

"""Linked previews must remain local, bounded and independent of pagination."""

import json
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from worker import reader
from worker.api import app
from worker.database import connect
from worker.ingest import exclude, ingest_page, queue


def record(pid, uid, **fields):
    return {
        "id": pid,
        "author": {
            "id": uid,
            "name": "User " + uid,
            "handle": "user" + uid,
            "bio": "private bio",
        },
        "text": "Post " + pid,
        "createdAt": "2025-01-02T03:04:05Z",
        **fields,
    }


class ContextTests(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.client = app.test_client()
        self.enterContext(
            patch(
                "worker.sources.request_json",
                side_effect=AssertionError("read went online"),
            )
        )

    def save(self, *posts):
        ingest_page(
            self.db,
            {"posts": list(posts)},
            "fxembed",
            endpoint="fxembed-v2-conversation",
            profile_ids={"1"},
        )

    def test_profile_replies_batch_the_visible_parents_once_without_promoting_them(self):
        self.save(
            record("2001", "1", kind="reply", replyTo="4000"),
            record("2002", "1", kind="reply", replyTo="4000"),
            record("2003", "1", kind="reply", replyTo="5000"),
            record("4000", "4", kind="reply", _context=True, replyTo="6000", quoteId="7000",
                   text="Shared", media=[{"kind": "image", "url": "https://pbs.twimg.com/media/img.jpg"}]),
            record("5000", "5", _context=True, text="Second page"),
            record("6000", "6", _context=True, text="Do not expand recursively"),
            record("7000", "7", _context=True, text="Citation"),
        )
        args = {"owner": "1", "kind": "reply", "sort": "oldest", "limit": "2", "includeParents": "1"}
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            page = reader.feed(self.db, args)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(page["total"], 3)
            self.assertEqual(list(page["parents"]), ["4000"])
            parent = page["parents"]["4000"]
            self.assertEqual(parent["text"], "Shared")
            self.assertEqual(parent["parentAuthor"]["id"], "6")
            self.assertEqual(parent["quote"]["text"], "Citation")
            self.assertEqual(len(parent["media"]), 1)
            self.assertNotIn("Second page", json.dumps(page))
            self.assertNotIn("Do not expand recursively", json.dumps(page))
            second = reader.feed(self.db, dict(args, cursor=page["nextCursor"], includeTotal="0"))
            self.assertEqual(execute.call_count, 2)
            self.assertEqual(list(second["parents"]), ["5000"])
            self.assertIsNone(second["nextCursor"])
        self.assertNotIn("parents", reader.feed(self.db, dict(args, owner=None)))

    def test_parent_notice_needs_evidence_and_does_not_replace_visible_snapshots(self):
        self.save(
            record("11", "1", kind="reply", replyTo="21"),
            record("12", "1", kind="reply", replyTo="22"),
            record("13", "1", kind="reply", replyTo="23"),
            record("14", "1", kind="reply", replyTo="24"),
            record("15", "1", kind="reply", replyTo="25"),
            record("23", "3", _context=True, text="Saved"),
            record("24", "4", _context=True, text="Excluded"),
            record("25", "5", _context=True, text="Not readable"),
        )
        self.db.execute("""INSERT INTO remote_posts(post_id,reason)
            VALUES ('21','deleted'),('23','deleted'),('24','deleted')""")
        exclude(self.db, "24")
        self.db.execute("UPDATE posts SET availability='unavailable' WHERE post_id='25'")
        self.db.execute("INSERT INTO remote_accounts(handle,user_id,reason) VALUES ('user5','5','suspended')")
        page = reader.feed(self.db, {"owner": "1", "kind": "reply", "includeParents": "1"})
        self.assertEqual(set(page["parents"]), {"21", "23", "25"})
        self.assertEqual(page["parents"]["21"], {"id": "21", "unavailable": "deleted"})
        self.assertEqual(page["parents"]["25"], {"id": "25", "unavailable": "suspended"})
        self.assertEqual(page["parents"]["23"]["text"], "Saved")
        self.assertNotIn("Not readable", json.dumps(page))
        for post, reason in (("11", "deleted"), ("12", None), ("13", None), ("14", None), ("15", "suspended")):
            self.assertEqual(reader.detail(self.db, post).get("parentUnavailable"), reason)
        self.db.execute("UPDATE remote_posts SET resolved_at=now()")
        self.assertIsNone(reader.detail(self.db, "11").get("parentUnavailable"))

    def test_reply_context_uses_the_reply_switch_even_before_an_unrelated_event(self):
        from worker import capture_plan, jobs

        items = [
            record("28", "1"),
            record("21", "2", kind="reply", replyTo="20", quoteId="19"),
            record("19", "3", _context=True),
            record("22", "1", kind="reply", replyTo="21"),
            record("23", "1"),
        ]
        page = jobs.owned_timeline(items, "1", with_replies=True)
        replies = capture_plan.selected(page, {"original": False})
        self.assertEqual([p["id"] for p in replies], ["21", "19", "22"])
        originals = capture_plan.selected(page, {"reply": False})
        self.assertEqual([p["id"] for p in originals], ["28", "23"])

    def test_feed_notice_is_typed_linked_only_and_never_includes_denied_content(self):
        from worker import sources

        notice = {"id": "30", "author": {"id": "3"}, "type": "tombstone",
                  "reason": "suspended", "text": "Do not keep"}
        row = {"id": "31", "author": {"id": "1"}, "text": "Reply", "replying_to_status": "30"}
        fixture = {"code": 200, "results": [notice, row]}
        with patch("worker.sources.request_json", return_value=fixture):
            page, _ = sources.fetch_page("fxembed", "timeline", "id:1", None)
        self.assertEqual(len(page), 1)
        self.assertNotIn("Do not keep", json.dumps(page))
        self.save(*page)
        self.assertEqual(reader.detail(self.db, "31").get("parentUnavailable"), "suspended")
        self.save(record("30", "3", _context=True))
        self.assertIsNone(reader.detail(self.db, "31").get("parentUnavailable"))
        for bad in [dict(notice, id="32"), dict(notice, promoted=True),
                    dict(notice, provider="other"), dict(notice, type="user_card")]:
            with patch("worker.sources.request_json", return_value={"code": 200, "results": [bad, row]}):
                page, _ = sources.fetch_page("fxembed", "timeline", "id:1", None)
            self.assertNotIn("_parentNotice", page[-1])
        with patch("worker.sources.request_json", return_value={
            "code": 200, "results": [notice, dict(notice, reason="deleted"), row],
        }):
            page, _ = sources.fetch_page("fxembed", "timeline", "id:1", None)
        self.assertNotIn("_parentNotice", page[-1])

    def test_linked_pages_have_one_read_and_keep_exact_preview_boundaries(self):
        self.save(
            record("2001", "1", kind="reply", quoteId="4000", replyTo="5000"),
            record("2002", "1", kind="reply", quoteId="4000", replyTo="4000"),
            record("2003", "1", kind="reply", quoteId="5000", replyTo="4000"),
            record("4000", "4", _context=True, text="Shared", createdAt="2025-01-02T03:04:05.126Z"),
            record("5000", "5", _context=True, text="Second page"),
        )
        args = {"owner": "1", "kind": "reply", "sort": "oldest", "limit": "2"}
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            page = reader.feed(self.db, args)
            self.assertEqual(execute.call_count, 1)
            self.assertEqual(page["total"], 3)
            self.assertEqual([p["id"] for p in page["posts"]], ["2001", "2002"])
            self.assertNotIn("Second page", json.dumps(page))
            self.assertEqual([p["parentAuthor"]["id"] for p in page["posts"]], ["5", "4"])
            for p in page["posts"]:
                self.assertEqual(p["quote"]["createdAt"], "2025-01-02T03:04:05.126000+00:00")
                self.assertEqual(p["quote"]["text"], "Shared")
                self.assertFalse(any(k.startswith("_") for k in p))
            second = reader.feed(self.db, dict(args, cursor=page["nextCursor"], includeTotal="0"))
            self.assertEqual(execute.call_count, 2)
            self.assertIsNone(second["nextCursor"])
            self.assertEqual(second["posts"][0]["quote"]["text"], "Second page")
            self.assertEqual(second["posts"][0]["parentAuthor"]["id"], "4")

    def test_feed_hydrates_many_off_page_links_in_one_query_after_refresh(self):
        quoted = record(
            "500",
            "5",
            _context=True,
            bookmarked=True,
            liked=True,
            quoteId="600",
            article="Long article",
            media=[
                {
                    "kind": "image",
                    "url": "https://pbs.twimg.com/media/local.jpg",
                    "alt": "Cover",
                },
                {
                    "kind": "image",
                    "url": "https://pbs.twimg.com/media/hidden.jpg",
                    "alt": "Hidden",
                },
            ],
        )
        self.save(
            quoted, record("600", "6", _context=True, text="Do not expand recursively")
        )
        self.save(
            *[
                record(str(100 + i), "1", quoteId="500", kind="reply", replyTo="700")
                for i in range(40)
            ]
        )
        self.save(
            record("700", "7", _context=True, text="Parent text must not be embedded")
        )
        self.save(record("500", "5", _context=True, text="Refreshed quote"))
        self.db.execute("""UPDATE media_variants SET state='not_selected',required_for_slot=false
            WHERE slot_id IN (SELECT slot_id FROM media_slots WHERE slot_index=1)""")
        before = self.db.execute("SELECT count(*) n FROM jobs").fetchone()
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            feed = self.client.get("/api/feed?owner=1").json
        self.assertEqual(feed["total"], 40)
        self.assertLessEqual(execute.call_count, 3)
        for post in feed["posts"]:
            self.assertEqual(post["parentAuthor"]["id"], "7")
            quote = post["quote"]
            self.assertEqual(
                (quote["id"], quote["text"], quote["article"]),
                ("500", "Refreshed quote", "Long article"),
            )
            self.assertEqual(quote["author"]["handle"], "user5")
            self.assertEqual([m["alt"] for m in quote["media"]], ["Cover"])
            self.assertIsNone(quote["media"][0]["url"])
            self.assertEqual(
                set(quote), {"id", "createdAt", "author", "media", "text", "article"}
            )
            self.assertNotIn("bio", quote["author"])
        for hidden in (
            "pbs.twimg.com",
            "Hidden",
            "Parent text must not be embedded",
            "Do not expand recursively",
        ):
            self.assertNotIn(hidden, json.dumps(feed))
        self.assertEqual(
            self.db.execute("SELECT count(*) n FROM jobs").fetchone(), before
        )

    def test_detail_hydrates_parent_and_reply_quotes_with_depth_without_promoting_authors(
        self,
    ):
        queue(self.db, "status", "manual", {"id": "100", "source": "fxembed"})
        self.save(
            record("90", "9", quoteId="500", _context=True),
            record("100", "1", kind="reply", replyTo="90", quoteId="500"),
            record("101", "2", kind="reply", replyTo="100", quoteId="500"),
            record("102", "3", kind="reply", replyTo="101", quoteId="600"),
            record("500", "5", _context=True),
            record("600", "6", _context=True, text="q" * 4000, article="a" * 3000),
        )
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            detail = self.client.get("/api/posts/100").json
        self.assertLessEqual(execute.call_count, 6)
        self.assertEqual(detail["parent"]["quote"]["text"], "Post 500")
        self.assertEqual(detail["quote"]["id"], "500")
        child, nested = detail["replies"]
        self.assertEqual(
            (child["depth"], child["parentAuthor"]["id"], child["quote"]["id"]),
            (1, "1", "500"),
        )
        self.assertEqual(
            (nested["depth"], nested["parentAuthor"]["id"], nested["quote"]["id"]),
            (2, "2", "600"),
        )
        self.assertEqual(len(nested["quote"]["text"]), 2048)
        self.assertEqual(len(nested["quote"]["article"]), 2048)
        self.assertEqual(
            len(self.client.get("/api/posts/600").json["post"]["text"]), 4000
        )
        self.assertEqual([a["id"] for a in reader.accounts(self.db)], ["1"])

    def test_unavailable_context_never_returns_a_fallback_preview(self):
        self.save(
            record("100", "1", quoteId="501", replyTo="502", kind="reply"),
            record("101", "1", quoteId="502"),
            record("102", "1", quoteId="503"),
            record("103", "1", quoteId="504"),
            record("501", "2", text="excluded"),
            record("502", "3", text="restricted"),
            record(
                "503", "4", text="protected", _evidence={"author": {"protected": True}}
            ),
        )
        exclude(self.db, "501")
        self.db.execute(
            "UPDATE posts SET availability='restricted' WHERE post_id='502'"
        )
        feed = reader.feed(self.db, {"owner": "1"})
        self.assertEqual(feed["total"], 4)
        for row in feed["posts"]:
            self.assertIsNone(row["quote"])
            if row["replyTo"]:
                self.assertIsNone(row["parentAuthor"])
            result = reader.detail(self.db, row["id"])
            self.assertIsNone(result["quote"])
            self.assertIsNone(result["parent"])

    def test_imported_reply_without_kind_does_not_promote_its_author(self):
        # Historical normalized records can carry kind=original alongside a
        # replyTo relation. A subsequent manual request is still a real root.
        root = record("100", "1")
        reply = record("101", "2", replyTo="100")
        repost = record("101", "2", kind="repost", replyTo="100", owner={"id": "3"})
        ingest_page(self.db, {"posts": [root, reply, repost]})
        self.assertEqual({a["id"] for a in reader.accounts(self.db)}, {"1", "3"})
        self.assertEqual(
            reader.detail(self.db, "100")["replies"][0]["author"]["id"], "2"
        )
        queue(self.db, "status", "manual", {"id": "101", "source": "fxembed"})
        self.assertEqual({a["id"] for a in reader.accounts(self.db)}, {"1", "2", "3"})

    def test_no_context_means_no_extra_query(self):
        self.save(record("100", "1"))
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            page = reader.feed(self.db, {})
        self.assertEqual(page["total"], 1)
        self.assertEqual(execute.call_count, 1)

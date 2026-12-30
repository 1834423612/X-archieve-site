import unittest
from contextlib import nullcontext
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import exclude, ingest_page

AUTHOR = {"id": "888", "handle": "thread"}


def child(pid, parent="9000"):
    return {
        "id": str(pid),
        "author": AUTHOR,
        "text": f"reply {pid}",
        "kind": "reply",
        "replyTo": str(parent),
    }


class ReplyPages(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch("worker.api.connect", return_value=nullcontext(self.db))
        )
        self.client = app.test_client()
        ingest_page(
            self.db, {"posts": [{"id": "9000", "author": AUTHOR, "text": "root"}]}
        )

    def get(self, cursor=None, status=200, pid="9000", **params):
        if cursor is not None:
            params["replyCursor"] = cursor
        res = self.client.get("/api/posts/" + pid, query_string=params)
        self.assertEqual(res.status_code, status)
        return res.json

    def test_over_500_nested_replies_keyset_is_anchored_and_pages_are_light(self):
        # The newest chain spans the page boundary. Other replies have the
        # same (missing) publication time and must use the stable event tie break.
        flat = list(range(10000, 10509))
        deep = list(range(20000, 20052))
        posts = [child(n) for n in flat] + [
            child(n, n - 1 if i else "9000") for i, n in enumerate(deep)
        ]
        for i in range(0, len(posts), 50):
            ingest_page(self.db, {"posts": posts[i : i + 50]})
        page = self.get()
        self.assertEqual(page["foldedReplyCount"], 0)
        self.assertEqual(len(page["replies"]), 40)
        self.assertTrue(page["repliesTruncated"])
        self.assertIn("versions", page)
        seen = list(page["replies"])
        cursor = page["replyCursor"]
        self.get(cursor, 400, pid="10000")
        self.get("bad-cursor", 400)
        self.get(cursor, 404, eventId="932")
        ingest_page(self.db, {"posts": [child(50001)]})
        while cursor:
            page = self.get(cursor)
            self.assertNotIn("post", page)
            self.assertNotIn("versions", page)
            self.assertLessEqual(len(page["replies"]), 40)
            self.assertNotEqual(cursor, page["replyCursor"])
            cursor = page["replyCursor"]
            seen += page["replies"]
            self.assertLessEqual(len(seen), len(posts))
        self.assertEqual([int(p["id"]) for p in seen], deep + flat[::-1])
        self.assertEqual(seen[40]["depth"], 41)
        self.assertEqual(seen[40]["parentAuthor"]["id"], AUTHOR["id"])
        self.assertFalse(page["repliesTruncated"])
        self.assertEqual(self.get()["replies"][0]["id"], "50001")

    def test_folded_page_spans_many_rows_without_mislabeling_children_or_leaking_into_main(
        self,
    ):
        rows = [child(12)] + [child(i, 12) for i in range(100, 144)] + [child(13)]
        ingest_page(self.db, {"posts": rows})
        self.db.execute("""INSERT INTO reply_labels(post_id,parent_id,label,evidence)
                           VALUES ('12','9000','probable_spam','prompt')""")
        head = self.get()
        self.assertEqual([r["id"] for r in head["replies"]], ["13"])
        self.assertEqual(head["foldedReplyCount"], 45)
        self.assertNotIn("reply 12", str(head))
        first = self.get(head["foldedReplyCursor"])
        self.assertEqual(first["replies"][0]["replyVisibility"], "probable_spam")
        self.assertNotIn("replyVisibility", first["replies"][1])
        self.assertEqual(len(first["replies"]), 40)
        exclude(self.db, first["replies"][-1]["id"])
        self.assertEqual(len(self.get(first["replyCursor"])["replies"]), 5)
        exclude(self.db, "9000")
        self.get(first["replyCursor"], 404)

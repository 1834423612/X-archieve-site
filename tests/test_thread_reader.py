import unittest

from worker.database import connect
from worker.ingest import ingest_page
from worker.reader import accounts, detail, feed


class ThreadReaderTest(unittest.TestCase):
    def test_nested_replies_and_older_attachments_survive_edits(self):
        with connect() as db:
            author = {"id": "99223", "handle": "writer"}
            root = {
                "id": "99220",
                "author": author,
                "text": "first",
                "article": "previous",
                "media": [
                    {"kind": "image", "url": "https://pbs.twimg.com/media/example.jpg"}
                ],
            }
            ingest_page(db, {"posts": [root]})
            ingest_page(
                db,
                {
                    "posts": [
                        dict(
                            root,
                            text="second",
                            media=[
                                {
                                    "kind": "image",
                                    "url": "https://pbs.twimg.com/media/update.jpg",
                                }
                            ],
                        ),
                        {
                            "id": "99221",
                            "author": author,
                            "text": "child",
                            "kind": "reply",
                            "replyTo": "99220",
                        },
                        {
                            "id": "99222",
                            "author": author,
                            "text": "nested",
                            "kind": "reply",
                            "replyTo": "99221",
                            "quoteId": "99220",
                        },
                    ]
                },
            )
            result = detail(db, "99220")
            self.assertEqual(
                [(p["id"], p["depth"]) for p in result["replies"]],
                [("99221", 1), ("99222", 2)],
            )
            before = result["versions"][-1]
            self.assertEqual(before["article"], "previous")
            self.assertNotEqual(
                before["media"][0]["id"], result["post"]["media"][0]["id"]
            )
            self.assertIsNone(before["media"][0]["url"])
            nested = detail(db, "99222")
            self.assertEqual(nested["parent"]["text"], "child")
            self.assertEqual(nested["quote"]["text"], "second")
            db.rollback()

    def test_following_is_local_and_archived_cursor_uses_capture_time(self):
        with connect() as db:
            ingest_page(
                db,
                {
                    "posts": [
                        {
                            "id": str(99500 + i),
                            "author": {"id": "99550", "handle": "reading"},
                            "text": "journal",
                            "createdAt": "2025-01-01T00:00:00Z",
                        }
                        for i in range(41)
                    ]
                },
            )
            ingest_page(
                db,
                {
                    "posts": [
                        {
                            "id": "99551",
                            "author": {"id": "99552", "handle": "elsewhere"},
                            "text": "else",
                        }
                    ]
                },
            )
            db.execute(
                "INSERT INTO targets(handle,source) VALUES ('reading','fxembed')"
            )
            params = {"following": "1", "sort": "archived"}
            self.assertEqual(accounts(db, limit=1)[0]["handle"], "reading")
            page = feed(db, params)
            self.assertEqual(page["total"], 41)
            self.assertEqual(page["posts"][0]["id"], "99540")
            tail = feed(db, dict(params, cursor=page["nextCursor"]))
            self.assertEqual([item["id"] for item in tail["posts"]], ["99500"])
            db.execute("UPDATE targets SET state='disabled' WHERE handle='reading'")
            self.assertEqual(feed(db, params)["total"], 0)
            db.rollback()

    def test_source_counts_are_a_snapshot_and_never_replace_local_marks(self):
        from worker.sources import convert

        row = {
            "type": "status",
            "id": "99561",
            "text": "snapshot",
            "author": {"id": "99562", "screen_name": "writer"},
            "views": 876,
            "likes": 91,
            "reposts": 4,
            "replies": 7,
            "bookmarks": 2,
            "other": "should never be returned",
        }
        with connect() as db:
            ingest_page(db, {"posts": convert(row, False)}, "fxembed")
            post = detail(db, "99561")["post"]
            self.assertEqual(
                post["metrics"],
                {"views": 876, "likes": 91, "reposts": 4, "replies": 7, "bookmarks": 2},
            )
            self.assertFalse(post["liked"])
            self.assertFalse(post["bookmarked"])
            self.assertNotIn("should never be returned", str(post))
            db.rollback()

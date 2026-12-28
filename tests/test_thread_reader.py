import unittest

from worker.database import connect
from worker.ingest import exclude, ingest_page
from worker.reader import accounts, detail, feed


class ThreadReaderTest(unittest.TestCase):
    def test_unavailable_replies_keep_only_the_thread_edge_and_safe_reason(self):
        with connect() as db:
            counts = """SELECT (SELECT count(*) FROM media_variants) AS media,
                               (SELECT count(*) FROM jobs) AS jobs"""
            before = db.execute(counts).fetchone()
            parent = {"id": "100", "text": "public"}
            restricted = {
                "id": "102",
                "replyTo": "100",
                "_unavailable": True,
                "_unavailableReason": "protected",
                "author": {"id": "999", "handle": "hidden"},
                "text": "hidden",
                "article": "hidden",
                "_evidence": {"text": "hidden"},
                "media": [{"kind": "image", "url": "https://example.org/hidden"}],
            }
            ingest_page(
                db,
                {
                    "posts": [
                        restricted,
                        parent,
                        dict(restricted, id="103", _unavailableReason="hidden"),
                        {
                            "id": "104",
                            "replyTo": "102",
                            "kind": "reply",
                            "text": "public child",
                        },
                    ]
                },
                "fxembed",
            )
            replies = detail(db, "100")["replies"]
            self.assertEqual(
                replies[:2],
                [
                    {
                        "id": "103",
                        "replyTo": "100",
                        "depth": 1,
                        "unavailable": "unavailable",
                    },
                    {
                        "id": "102",
                        "replyTo": "100",
                        "depth": 1,
                        "unavailable": "protected",
                    },
                ],
            )
            self.assertEqual(
                (replies[2]["depth"], replies[2]["text"]), (2, "public child")
            )
            self.assertIsNone(replies[2]["parentAuthor"])
            self.assertIsNone(detail(db, "102"))
            self.assertEqual(feed(db, {})["total"], 2)
            self.assertIsNone(
                db.execute("SELECT FROM users WHERE user_id='999'").fetchone()
            )
            self.assertEqual(db.execute(counts).fetchone(), before)
            for table in ("post_versions", "source_records", "marks"):
                query = f"SELECT FROM {table} WHERE post_id IN ('102','103')"
                self.assertIsNone(db.execute(query).fetchone(), table)
            self.assertNotIn(
                "hidden", str(db.execute("SELECT body FROM captured_items").fetchall())
            )
            db.rollback()

    def test_stub_can_upgrade_without_downgrading_or_reviving_an_exclusion(self):
        with connect() as db:
            marker = {
                "id": "202",
                "replyTo": "200",
                "_unavailable": True,
                "_unavailableReason": "deleted",
            }
            ingest_page(
                db, {"posts": [{"id": "200", "text": "root"}, marker]}, "fxembed"
            )
            self.assertEqual(detail(db, "200")["replies"][0]["unavailable"], "deleted")
            public = {"id": "202", "replyTo": "200", "kind": "reply", "text": "saved"}
            ingest_page(db, {"posts": [public]}, "fxembed")
            ingest_page(
                db,
                {"posts": [marker, dict(marker, id="203", replyTo="404")]},
                "fxembed",
            )
            self.assertEqual(
                [r["text"] for r in detail(db, "200")["replies"]], ["saved"]
            )
            self.assertIsNone(
                db.execute("SELECT FROM posts WHERE post_id='203'").fetchone()
            )
            exclude(db, "202")
            ingest_page(db, {"posts": [marker]}, "fxembed")
            self.assertFalse(detail(db, "200")["replies"])
            db.rollback()

    def test_incomplete_marker_does_not_block_other_replies_or_link_an_unrelated_post(
        self,
    ):
        with connect() as db:
            marker = {"id": "302", "_unavailable": True, "text": "hidden"}
            ingest_page(
                db,
                {
                    "posts": [
                        {"id": "300", "text": "root"},
                        marker,
                        dict(marker, id="303", replyTo="303"),
                        dict(marker, id="304", replyTo="300"),
                        {"id": "304", "text": "elsewhere"},
                        {
                            "id": "305",
                            "replyTo": "300",
                            "text": "valid",
                            "kind": "reply",
                        },
                    ]
                },
                "fxembed",
            )
            self.assertEqual([r["id"] for r in detail(db, "300")["replies"]], ["305"])
            self.assertIsNone(
                db.execute(
                    "SELECT FROM posts WHERE post_id IN ('302','303')"
                ).fetchone()
            )
            self.assertEqual(detail(db, "304")["post"]["text"], "elsewhere")
            db.rollback()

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

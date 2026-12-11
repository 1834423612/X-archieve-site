import unittest

from worker.database import connect
from worker.ingest import ingest_page
from worker.reader import feed


class FeedOrderTest(unittest.TestCase):
    def test_filtered_total_and_oldest_cursor(self):
        with connect() as db:
            posts = [
                {
                    "id": str(8000 + i),
                    "author": {"id": "808"},
                    "text": "filter",
                    "createdAt": "2025-02-01T00:00:00Z",
                }
                for i in range(42)
            ]
            posts.append({"id": "8100", "author": {"id": "808"}, "text": "filter"})
            ingest_page(db, {"posts": posts})
            page = feed(db, {"sort": "oldest", "q": "filter"})
            self.assertEqual(page["total"], 43)
            self.assertEqual(page["posts"][0]["id"], "8000")
            tail = feed(db, {"sort": "oldest", "q": "filter", "cursor": page["nextCursor"]})
            self.assertEqual([p["id"] for p in tail["posts"]], ["8040", "8041", "8100"])
            self.assertEqual(tail["total"], 43)
            self.assertEqual(feed(db, {"q": "missing"})["total"], 0)
            db.rollback()

    def test_search_uses_displayed_author_and_profile_uses_timeline_owner(self):
        with connect() as db:
            ingest_page(
                db,
                {
                    "posts": [
                        {
                            "id": "822",
                            "author": {"id": "82", "handle": "author"},
                            "kind": "repost",
                            "owner": {"id": "84", "handle": "curator"},
                            "text": "archived reply",
                        }
                    ]
                },
            )
            self.assertEqual(feed(db, {"author": "author"})["total"], 1)
            self.assertEqual(feed(db, {"author": "curator"})["total"], 0)
            self.assertEqual(feed(db, {"owner": "curator"})["total"], 1)
            db.rollback()

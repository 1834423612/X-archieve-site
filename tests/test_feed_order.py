import unittest
from unittest.mock import patch

from worker.database import connect
from worker.ingest import ingest_page
from worker.reader import feed


class FeedOrderTest(unittest.TestCase):
    def test_latest_seeks_through_undated_events_without_duplicates(self):
        with connect() as db:
            posts = [{"id": str(9100 + i), "author": {"id": "901"}} for i in range(85)]
            for post in posts[:17]:
                post["createdAt"] = "2025-01-01T00:00:00Z"
            ingest_page(db, {"posts": posts})
            ids, cursor = [], None
            for _ in range(3):
                page = feed(db, {"cursor": cursor, "includeTotal": "0"})
                ids.extend(p["id"] for p in page["posts"])
                cursor = page["nextCursor"]
            self.assertIsNone(cursor)
            self.assertEqual(ids, [p["id"] for p in posts[16::-1] + posts[:16:-1]])
            db.rollback()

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
            with patch.object(db, "execute", wraps=db.execute) as execute:
                self.assertEqual(feed(db, {"q": "filter", "countOnly": "1"}), {"total": 43})
                self.assertEqual(execute.call_count, 1)
                execute.reset_mock()
                more = feed(db, {"sort": "oldest", "q": "filter", "cursor": page["nextCursor"], "includeTotal": "0"})
                self.assertEqual(more["posts"], tail["posts"])
                self.assertIsNone(more["total"])
                self.assertEqual(execute.call_count, 1)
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

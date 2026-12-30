import unittest
from unittest.mock import patch

from worker.database import connect
from worker.ingest import ingest_page
from worker.reader import feed


class FeedOrderTest(unittest.TestCase):
    def test_profile_first_page_uses_one_read_and_seeks_with_a_larger_followup(self):
        with connect() as db:
            author = {"id": "901", "handle": "Local_User"}
            posts = [{"id": str(9100 + i), "author": author} for i in range(86)]
            for post in posts[:60]:
                post["createdAt"] = "2025-01-01T00:00:00Z"
            ingest_page(db, {"posts": posts})
            args = {"owner": "901", "kind": "original", "limit": "12"}
            with patch.object(db, "execute", wraps=db.execute) as execute:
                page = feed(db, args)
                self.assertEqual(execute.call_count, 1)
                self.assertEqual(len(page["posts"]), 12)
                self.assertEqual(page["total"], 86)
                self.assertNotIn("_total", page["posts"][0])
                self.assertNotIn("pinned", page["posts"][0])
                head = ",".join(p["eventId"] for p in page["posts"])
                self.assertEqual(feed(db, dict(args, checkHead=head)), {"unchanged": True})
                self.assertEqual(execute.call_count, 2)
                ids = [p["id"] for p in page["posts"]]
                for n in (40, 34):
                    execute.reset_mock()
                    page = feed(db, dict(args, cursor=page["nextCursor"], limit="40", includeTotal="0"))
                    self.assertEqual(execute.call_count, 1)
                    self.assertIsNone(page["total"])
                    self.assertEqual(len(page["posts"]), n)
                    ids.extend(p["id"] for p in page["posts"])
            self.assertIsNone(page["nextCursor"])
            self.assertEqual(ids, [p["id"] for p in posts[59::-1] + posts[:59:-1]])
            self.assertEqual(feed(db, dict(args, owner="@local_USER", countOnly="1")), {"total": 86})
            self.assertEqual(feed(db, dict(args, owner="9999")), {"total": 0, "posts": [], "nextCursor": None})
            for invalid in ("-1", "0", "41", "100000", "3.5", ""):
                with self.assertRaises(ValueError):
                    feed(db, dict(args, limit=invalid))
            db.rollback()

    def test_owner_key_page_excludes_events_without_a_selected_version_even_when_pinned(self):
        with connect() as db:
            author = {"id": "960", "handle": "Partial"}
            ingest_page(db, {"posts": [
                {"id": str(pid), "author": author, "text": str(pid)} for pid in range(981, 988)
            ]})
            db.execute("INSERT INTO profile_pins(user_id,post_id) VALUES ('960','987')")
            db.execute("UPDATE posts SET selected_version_id=NULL WHERE post_id IN ('987','985','983')")
            for owner in ("960", "@Partial"):
                args = {"owner": owner, "kind": "original", "limit": "2"}
                first = feed(db, args)
                second = feed(db, dict(args, cursor=first["nextCursor"]))
                self.assertEqual(first["total"], 4)
                self.assertEqual(second["total"], 4)
                self.assertEqual(feed(db, dict(args, countOnly="1")), {"total": 4})
                self.assertIsNone(second["nextCursor"])
                self.assertEqual([p["id"] for p in first["posts"] + second["posts"]],
                                 ["986", "984", "982", "981"])
                self.assertEqual(feed(db, dict(args, checkHead=",".join(
                    p["eventId"] for p in first["posts"]
                ))), {"unchanged": True})
            db.rollback()

    def test_numeric_uid_does_not_mix_in_a_numeric_handle(self):
        from worker.reader import accounts

        with connect() as db:
            ingest_page(db, {"posts": [
                {"id": "9911", "author": {"id": "901", "handle": "one"}},
                {"id": "9912", "author": {"id": "902", "handle": "901"}},
            ]})
            self.assertEqual(accounts(db, "901")["id"], "901")
            self.assertEqual(accounts(db, "one")["id"], "901")
            self.assertEqual([p["id"] for p in feed(db, {"owner": "901"})["posts"]], ["9911"])
            self.assertEqual([p["id"] for p in feed(db, {"owner": "@901"})["posts"]], ["9912"])
            db.rollback()

    def test_omitted_count_and_pinned_reply_survive_different_page_sizes(self):
        with connect() as db:
            author = {"id": "51", "handle": "River"}
            posts = [{"id": str(700 + i), "author": author} for i in range(7)]
            posts[0]["kind"] = "reply"
            ingest_page(db, {"posts": posts})
            db.execute("INSERT INTO profile_pins(user_id,post_id) VALUES ('51','700')")
            query = {"owner": "51", "kind": "original", "limit": "2"}
            page = feed(db, query)
            self.assertEqual(page["total"], 7)
            self.assertEqual([post["id"] for post in page["posts"]], ["700", "706"])
            self.assertTrue(page["posts"][0]["pinned"])
            head = ",".join(p["eventId"] for p in page["posts"])
            self.assertEqual(feed(db, dict(query, checkHead=head)), {"unchanged": True})
            self.assertEqual(feed(db, dict(query, owner="@river", checkHead=head)), {"unchanged": True})
            self.assertNotIn("pinned", page["posts"][1])
            rest = feed(db, dict(query, cursor=page["nextCursor"], limit="5"))
            self.assertEqual([post["id"] for post in rest["posts"]], ["705", "704", "703", "702", "701"])
            self.assertEqual(rest["total"], 7)
            self.assertIsNone(rest["nextCursor"])
            self.assertEqual(feed(db, dict(query, countOnly="1", includeTotal="0")), {"total": 7})
            only_pin = feed(db, dict(query, limit="1"))
            after_pin = feed(db, dict(query, cursor=only_pin["nextCursor"], limit="6"))
            self.assertEqual([p["id"] for p in after_pin["posts"]], [str(n) for n in range(706, 700, -1)])
            self.assertIsNone(after_pin["nextCursor"])
            # A newly pinned post below the cursor must still be reachable.
            db.execute("UPDATE profile_pins SET post_id='701' WHERE user_id='51'")
            changed_head = feed(db, dict(query, checkHead=head))
            self.assertEqual([p["id"] for p in changed_head["posts"]], ["701", "706"])
            self.assertTrue(changed_head["posts"][0]["pinned"])
            changed = feed(db, dict(query, cursor=page["nextCursor"], limit="5", includeTotal="0"))
            self.assertEqual(changed["posts"], rest["posts"])
            with patch.object(db, "execute", wraps=db.execute) as execute:
                home = feed(db, {"limit": "3", "includeTotal": "0"})
                self.assertEqual(execute.call_count, 1)
                self.assertIsNone(home["total"])
                self.assertEqual(len(home["posts"]), 3)
            db.rollback()

    def test_handle_resolution_checks_current_holder_then_historical_uid(self):
        from worker.reader import accounts

        with connect() as db:
            for n, (uid, handle) in enumerate((("11", "Delta"), ("11", "Alpha"), ("22", "DeLTA"))):
                ingest_page(db, {"posts": [{"id": str(601 + n), "author": {"id": uid, "handle": handle}}]})
                self.assertEqual(accounts(db, "dElTa")["id"], uid)
                if n == 1:
                    self.assertEqual(feed(db, {"owner": "delta"})["total"], 0)
            self.assertEqual([p["id"] for p in feed(db, {"owner": "delta"})["posts"]], ["603"])
            self.assertEqual(accounts(db, "@ALPHA")["id"], "11")
            db.rollback()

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

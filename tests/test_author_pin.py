from unittest import TestCase

import test_api

from worker.ingest import ingest_page
from worker.reader import feed
from worker.remote_state import record_success


class AuthorPinTests(TestCase):
    def setUp(self):
        test_api.ApiTests.setUp(self)
        self.query = {"owner": "999", "kind": "original"}
        self.job = {
            "job_type": "timeline",
            "payload": {"source": "fxembed", "userId": "999", "handle": "testfolio"},
        }
        self.author = {"id": "999", "screen_name": "testfolio"}
        ingest_page(
            self.db,
            {
                "posts": [
                    {**self.post, "id": str(i), "createdAt": "2026-01-01T01:02:00Z"}
                    for i in range(2000, 2044)
                ]
            },
        )

    def test_only_promote_confirmed_pin_on_author_default_tab_and_never_repeat(self):
        record_success(
            self.db, self.job, [], {**self.author, "pinned_tweet_ids_str": ["912"]}
        )
        first = feed(self.db, self.query)
        self.assertEqual(first["posts"][0]["id"], "912")
        self.assertTrue(first["posts"][0]["pinned"])
        second = feed(self.db, {**self.query, "cursor": first["nextCursor"]})
        ids = [p["id"] for page in (first, second) for p in page["posts"]]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), first["total"])
        for query in (
            {},
            {"owner": "999"},
            {**self.query, "q": "星海"},
            {**self.query, "sort": "oldest"},
        ):
            self.assertFalse(
                any(p.get("pinned") for p in feed(self.db, query)["posts"])
            )

    def test_no_inference_from_community_pin_or_other_authors(self):
        for data in (
            {"community": {"is_pinned": True}},
            {"pinned_tweet_id": "non-numeric"},
            {"id": "1001", "pinned_tweet_id": "912"},
        ):
            record_success(self.db, self.job, [], {**self.author, **data})
        self.assertNotEqual(feed(self.db, self.query)["posts"][0]["id"], "912")
        evidence = {**self.author, "pinned_tweet_id": "912"}
        row = {**self.post, "_evidence": {"author": evidence}}
        record_success(self.db, self.job, [row], None)
        record_success(self.db, self.job, [], self.author)
        self.assertTrue(feed(self.db, self.query)["posts"][0]["pinned"])
        record_success(
            self.db, self.job, [], {**self.author, "pinned_tweet_ids_str": []}
        )
        self.assertNotEqual(feed(self.db, self.query)["posts"][0]["id"], "912")

"""Batch poll reads use the current viewer and the same media grants as detail."""

import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from worker import api, site_auth
from worker.database import connect
from worker.ingest import ingest_page


class PollApi(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_PASSWORD=""))
        self.connection = self.enterContext(patch.object(api, "connect", return_value=nullcontext(self.db)))
        self.identity = self.enterContext(patch.object(site_auth, "current_user"))
        self.enterContext(patch("worker.sources.request_json", side_effect=AssertionError))
        self.enterContext(patch("worker.api.open_object", side_effect=AssertionError))
        self.client = api.app.test_client()
        self.member = self.db.execute(
            "INSERT INTO site_users(username,password_hash) VALUES ('pollreader','fixture') RETURNING id,role"
        ).fetchone()
        self.identity.return_value = self.member
        poll = {"choices": [
            {"label": "Sun", "votes": 3, "imageUrl": "https://pbs.twimg.com/media/sun.png"},
            {"label": "Moon", "votes": 1},
        ], "final": True}
        post = {"text": "Test", "author": {"id": "7", "handle": "author"}}
        ingest_page(self.db, {"posts": [
            dict(post, id="88", poll=poll), dict(post, id="89", poll=poll), dict(post, id="90"),
        ]})
        self.db.execute(
            "INSERT INTO site_links(owner_id,kind,target) VALUES (%s,'status','88')", (self.member["id"],)
        )

    def read(self, ids):
        response = self.client.get("/api/polls?ids=" + ids)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        self.assertNotIn(b"twimg", response.data)
        self.assertNotIn(b"imageUrl", response.data)
        return response.json["polls"]

    def test_batch_skips_unlinked_nonpoll_and_missing_ids_and_does_not_fetch_sources(self):
        self.assertEqual(set(self.read("88,89,88,90,99")), {"88"})
        # Simulate the end of the previous viewer's transaction.
        self.db.execute("RESET search_path")
        self.identity.return_value = {"id": 1, "role": "admin"}
        jobs = self.db.execute("SELECT * FROM jobs ORDER BY job_id").fetchall()
        with patch.object(self.db, "execute", wraps=self.db.execute) as execute:
            result = self.read("88,89,90,99")
            self.assertEqual(execute.call_count, 1)
        self.assertEqual(self.db.execute("SELECT * FROM jobs ORDER BY job_id").fetchall(), jobs)
        self.assertEqual(set(result), {"88", "89"})
        self.assertEqual(result["88"]["totalVotes"], 4)
        self.assertEqual(result["88"]["choices"][0]["imageMedia"]["status"], "queued")
        self.assertEqual(result["88"], self.client.get("/api/posts/88").json["post"]["poll"])
        self.db.execute("INSERT INTO exclusions(post_id) VALUES ('89')")
        self.assertEqual(set(self.read("88,89")), {"88"})

    def test_hidden_and_protected_results_disappear_on_next_request(self):
        choice = self.read("88")["88"]["choices"][0]
        self.db.execute(
            "INSERT INTO site_hidden_media(owner_id,variant_id) VALUES (%s,%s)",
            (self.member["id"], choice["imageMedia"]["id"]),
        )
        hidden = self.read("88")["88"]["choices"][0]
        self.assertEqual(hidden, {"label": "Sun", "votes": 3, "percentage": 75})
        self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('7','author')")
        self.assertEqual(self.read("88"), {})
        self.db.execute("UPDATE site_users SET can_view_protected=true WHERE id=%s", (self.member["id"],))
        self.assertEqual(set(self.read("88,89")), {"88"})
        self.db.execute(
            "INSERT INTO site_marks(owner_id,post_id,hidden) VALUES (%s,'88',true)", (self.member["id"],)
        )
        self.assertEqual(self.read("88"), {})

    def test_login_and_batch_limits(self):
        path = "/api/polls?ids="
        self.identity.return_value = None
        self.assertEqual(self.client.get(path + "88").status_code, 401)
        self.identity.return_value = self.member
        self.assertEqual(self.client.get(path + "88", headers={"X-Archive-User": "0"}).status_code, 409)
        for ids in ("", "88,", "88&ids=89", "as", "0", "1" * 33, ",".join(["88"] * 33)):
            self.assertEqual(self.client.get(path + ids).status_code, 400, ids)
        self.connection.assert_not_called()
        self.assertEqual(set(self.read(",".join(["88"] * 32))), {"88"})

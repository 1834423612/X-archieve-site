import unittest

from worker.database import connect
from worker.ingest import exclude, ingest_page

POST = {
    "id": "9007199254740993123",
    "text": "完整正文 with long text",
    "author": {"id": "100", "handle": "folio", "name": "Folio"},
    "createdAt": "2024-01-02T03:04:05Z",
    "quoteId": "888",
    "media": [{"kind": "image", "url": "https://pbs.twimg.com/media/example.png"}],
}


class IngestTest(unittest.TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)

    def test_duplicate_sparse_delete_and_reimport(self):
        page = {"posts": [POST]}
        ingest_page(self.db, page)
        ingest_page(self.db, page)
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **POST,
                        "author": {"id": "100", "handle": "newfolio"},
                        "text": "短",
                        "complete": False,
                        "media": [],
                    }
                ]
            },
        )
        row = self.db.execute(
            "SELECT full_text FROM posts JOIN post_versions ON selected_version_id=version_id WHERE posts.post_id=%s",
            (POST["id"],),
        ).fetchone()
        self.assertEqual(row["full_text"], POST["text"])
        self.assertEqual(
            self.db.execute(
                "SELECT count(*) AS n FROM timeline_events WHERE displayed_post_id=%s", (POST["id"],)
            ).fetchone()["n"],
            1,
        )
        exclude(self.db, POST["id"])
        self.assertEqual(ingest_page(self.db, page)["excluded"], 1)
        self.assertFalse(
            self.db.execute("SELECT 1 FROM post_versions WHERE post_id=%s", (POST["id"],)).fetchone()
        )
        self.assertFalse(
            self.db.execute(
                "SELECT 1 FROM jobs WHERE job_type='download' AND payload->>'post'=%s", (POST["id"],)
            ).fetchone()
        )

    def test_repost_time_unknown_and_large_ids(self):
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        **POST,
                        "kind": "repost",
                        "owner": {"id": "200", "handle": "owner"},
                        "eventId": "300",
                    }
                ]
            },
        )
        event = self.db.execute(
            "SELECT event_at FROM timeline_events WHERE source_event_id='300'"
        ).fetchone()
        self.assertIsNone(event["event_at"])
        with self.assertRaises(ValueError):
            ingest_page(self.db, {"posts": [{**POST, "id": 9007199254740993}]})

from contextlib import nullcontext
from unittest import TestCase
from unittest.mock import patch

from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page


class AccountLimitTests(TestCase):
    def test_account_preview_does_not_shorten_full_list(self):
        with connect() as db, patch("worker.api.connect", return_value=nullcontext(db)):
            client = app.test_client()
            ingest_page(
                db,
                {
                    "posts": [
                        {
                            "id": str(i),
                            "author": {"id": str(i), "handle": "account" + str(i)},
                            "text": "ok",
                            "createdAt": "2026-01-01T00:00:00Z",
                        }
                        for i in range(3, 6)
                    ]
                },
            )
            for invalid in ("", "0", "-2", "21", "unknown"):
                self.assertEqual(client.get("/api/accounts?limit=" + invalid).status_code, 400)
            preview = client.get("/api/accounts?limit=2").json["accounts"]
            full = client.get("/api/accounts").json["accounts"]
            self.assertEqual(len(preview), 2)
            self.assertEqual(len(full), 3)
            self.assertTrue(all(item in full for item in preview))
            db.rollback()

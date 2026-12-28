"""Historical private wrappers have no trustworthy original user ID."""

import json
import os
from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from zipfile import ZipFile

from worker import api, reader
from worker.database import connect
from worker.ingest import ingest_page
from worker.portable import export_reader, verify_reader

OUTER = {"id": "71601", "handle": "outer_716"}
WRITER = {"id": "71602", "handle": "writer", "name": "Same handle, unrelated record"}
UNKNOWN = {"id": None, "handle": None, "name": None, "avatar": None}


def wrapper(pid, text, **fields):
    return {
        "kind": "repost",
        "id": pid,
        "eventId": pid,
        "author": OUTER,
        "owner": OUTER,
        "text": text,
        **fields,
    }


class LegacyRepostReader(TestCase):
    def setUp(self):
        self.db = connect()
        self.addCleanup(self.db.close)
        self.addCleanup(self.db.rollback)
        self.enterContext(
            patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="0", ARCHIVE_PASSWORD="")
        )
        self.enterContext(
            patch.object(api, "connect", return_value=nullcontext(self.db))
        )
        self.client = api.app.test_client()

    def save_private(self, *items):
        ingest_page(
            self.db, {"posts": list(items)}, "fxembed", endpoint="fxembed-session"
        )
        self.db.execute(
            """INSERT INTO private_fx_progress(job_id,kind,subject,author_uid)
               VALUES (71601,'timeline',%s,%s) ON CONFLICT DO NOTHING""",
            (OUTER["handle"], OUTER["id"]),
        )
        self.db.execute(
            """INSERT INTO private_fx_items(job_id,post_id)
               SELECT 71601,unnest(%s::text[]) ON CONFLICT DO NOTHING""",
            ([p["id"] for p in items],),
        )

    def test_list_detail_versions_and_quotes_use_each_snapshot_without_changing_storage(
        self,
    ):
        self.save_private(wrapper("71611", "转自 @OldName\nold text"))
        self.save_private(wrapper("71611", "转自 @writer\nnew text\n转自 @literal"))
        ingest_page(
            self.db,
            {
                "posts": [
                    {
                        "id": "71612",
                        "author": WRITER,
                        "text": "quote",
                        "quoteId": "71611",
                    }
                ]
            },
        )
        rows = self.client.get("/api/feed").json["posts"]
        by_id = {row["id"]: row for row in rows}
        detail = self.client.get("/api/posts/71611").json
        for row in (
            by_id["71611"],
            by_id["71612"]["quote"],
            detail["post"],
            detail["versions"][0],
        ):
            self.assertEqual(row["text"], "new text\n转自 @literal")
            self.assertEqual(row["repostAuthor"], {**UNKNOWN, "handle": "writer"})
        self.assertEqual(detail["post"]["owner"]["id"], OUTER["id"])
        old = detail["versions"][1]
        self.assertEqual(old["text"], "old text")
        self.assertEqual(old["repostAuthor"], {**UNKNOWN, "handle": "OldName"})
        stored = self.db.execute(
            "SELECT full_text FROM post_versions WHERE post_id='71611' ORDER BY version_id"
        ).fetchall()
        self.assertEqual(
            [r["full_text"] for r in stored],
            [
                "转自 @OldName\nold text",
                "转自 @writer\nnew text\n转自 @literal",
            ],
        )

    def test_unavailable_or_malformed_attribution_never_guesses_an_identity(self):
        self.save_private(
            wrapper("71613", "原帖不可用，仅保留转推记录。", complete=False),
            wrapper("71614", "转自 @invalid-name\nbody"),
            wrapper("71615", "转自 @writer"),
            wrapper("71616", "转自 @writer additional text"),
        )
        with patch.object(self.db, "execute", wraps=self.db.execute) as queries:
            rows = reader.feed(self.db, {"owner": OUTER["id"]})["posts"]
        self.assertLessEqual(queries.call_count, 2)
        by_id = {row["id"]: row for row in rows}
        for pid in ("71613", "71614", "71616"):
            self.assertEqual(by_id[pid]["repostAuthor"], UNKNOWN)
        self.assertEqual(by_id["71613"]["text"], "原帖不可用，仅保留转推记录。")
        self.assertEqual(by_id["71614"]["text"], "转自 @invalid-name\nbody")
        self.assertEqual(by_id["71615"]["text"], "")
        self.assertEqual(by_id["71615"]["repostAuthor"]["handle"], "writer")

    def test_regular_reposts_and_lookalikes_keep_the_original_text(self):
        text = "转自 @literal\npart of the post"
        self.save_private(
            wrapper("71621", text, eventId="71622", author=WRITER),
            wrapper("71623", text, eventId="71624"),
            wrapper("71625", text, author=WRITER),
            {"id": "71626", "author": OUTER, "text": text},
        )
        ingest_page(
            self.db,
            {"posts": [wrapper("71627", text)]},
            "fxembed",
            endpoint="fxembed-v2-status",
        )
        rows = reader.feed(self.db, {"owner": OUTER["id"]})["posts"]
        self.assertEqual(len(rows), 5)
        for post in rows:
            self.assertNotIn("repostAuthor", post)
            self.assertEqual(post["text"], text)
            self.assertFalse(any(key.startswith("_") for key in post))
            self.assertNotIn(
                "repostAuthor", reader.detail(self.db, post["id"])["versions"][0]
            )

    def test_restored_wrapper_and_offline_bundle_keep_only_the_recorded_handle(self):
        ingest_page(
            self.db, {"posts": [wrapper("71631", "转自 @writer\n正文")]}, "restore"
        )
        self.save_private(
            wrapper("71632", "原帖不可用，仅保留转推记录。", complete=False)
        )
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "copy.zip"
            self.assertEqual(export_reader(self.db, path, OUTER["id"])["events"], 2)
            verify_reader(path)
            with ZipFile(path) as archive:
                rows = [
                    json.loads(line)
                    for line in archive.read("events.jsonl").splitlines()
                ]
                data = archive.read("data.js").decode()
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(
            by_id["71631"]["repostAuthor"], {**UNKNOWN, "handle": "writer"}
        )
        self.assertEqual(by_id["71631"]["text"], "正文")
        self.assertEqual(by_id["71632"]["repostAuthor"], UNKNOWN)
        self.assertNotIn("转自 @writer", data)
        self.assertIn('"repostAuthor"', data)

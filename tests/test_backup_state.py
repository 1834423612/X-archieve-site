import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from worker.backup import export_bundle, restore_bundle
from worker.database import connect
from worker.ingest import exclude, ingest_page, queue
from worker.media import publish_file
from worker.reader import accounts


class BackupStateTests(unittest.TestCase):
    def test_subscription_and_orphan_profile_survive_restore(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            connect() as db,
            patch.dict(
                "os.environ",
                {
                    "ARCHIVE_MEDIA_ROOT": tmp + "/media",
                    "ARCHIVE_STORAGE": "local",
                    "ARCHIVE_INTENT_DIR": tmp + "/intent",
                },
            ),
        ):
            root = Path(tmp)
            journal = root / "journal"
            journal.mkdir()
            a = {"id": "121", "handle": "saved", "avatar": "https://pbs.twimg.com/profile_images/x.png"}
            ingest_page(db, {"posts": [{"id": "122", "author": a, "text": "delete this"}]})
            vid = db.execute(
                "SELECT variant_id FROM profile_assets JOIN media_variants USING(slot_id) WHERE user_id='121'"
            ).fetchone()["variant_id"]
            file = root / "avatar.png"
            Image.new("RGB", (2, 2)).save(file)
            publish_file(db, vid, file)
            exclude(db, "122")
            db.execute(
                "INSERT INTO targets(handle,source,user_id,state) VALUES ('saved','fxembed','121','syncing')"
            )
            queue(db, "timeline", "saved-run", {"scope": "run", "handle": "saved", "source": "fxembed"})
            db.execute(
                "INSERT INTO source_progress(scope,cursor,state,pages) VALUES ('run:fxembed','next','in_progress',2)"
            )
            export_bundle(db, root / "copy.zip")
            db.rollback()
            restore_bundle(db, root / "copy.zip", journal)
            self.assertTrue(accounts(db, "121")["avatar"].startswith("/api/media/"))
            self.assertEqual(
                db.execute("SELECT user_id FROM targets WHERE handle='saved'").fetchone()["user_id"],
                "121",
            )
            self.assertEqual(
                db.execute("SELECT cursor FROM source_progress WHERE scope='run:fxembed'").fetchone()[
                    "cursor"
                ],
                "next",
            )
            self.assertTrue(
                db.execute(
                    "SELECT 1 FROM jobs WHERE dedupe_key='saved-run' AND state='ready'"
                ).fetchone()
            )
            db.rollback()

import hashlib
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import test_organize
from PIL import Image

from worker.backup import export_bundle, restore_bundle
from worker.ingest import ingest_page
from worker.journal import journal_dir
from worker.media import (
    collect_replica,
    finish_upload,
    plan_upload,
    publish_file,
    put,
    record_bytes,
)


class MediaFixture(unittest.TestCase):
    setUp = test_organize.OrganizeTest.setUp

    def variant(self, pid):
        return self.db.execute(
            """SELECT variant_id FROM post_versions JOIN media_slots ON post_version_id=version_id
            JOIN media_variants USING(slot_id) WHERE post_id=%s""",
            (pid,),
        ).fetchone()["variant_id"]

    def with_media(self, pid):
        return {
            **self.post,
            "id": pid,
            "media": [
                {
                    "kind": "image",
                    "url": f"https://pbs.twimg.com/media/image{pid}?token=private-info",
                }
            ],
        }


class MediaCleanupTests(MediaFixture):
    def test_avatar_remains_readable_after_a_matching_post_is_removed(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "avatar.png"
            Image.new("RGB", (8, 6)).save(file)
            item = self.with_media("913")
            item["author"] = {**self.post["author"], "avatar": "https://pbs.twimg.com/avatar.png"}
            ingest_page(self.db, {"posts": [item]})
            avatar = self.db.execute(
                """SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id)
                   WHERE user_snapshot_id IS NOT NULL"""
            ).fetchone()["variant_id"]
            rid = publish_file(self.db, avatar, file)
            self.assertEqual(publish_file(self.db, self.variant("913"), file), rid)
            result = self.client.delete("/api/posts/913").json
            self.assertEqual(result["sharedObjects"], 1)
            self.assertEqual(result["cleanup"], {})
            self.assertEqual(record_bytes(self.db, avatar), file.read_bytes())

    def test_second_inflight_copy_is_not_retired_under_its_writer(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "same.png"
            Image.new("RGB", (8, 6)).save(file)
            ingest_page(self.db, {"posts": [self.with_media("913"), self.with_media("914")]})
            a, b = self.variant("913"), self.variant("914")
            sha = hashlib.sha256(file.read_bytes()).hexdigest()
            active, _ = plan_upload(self.db, b, sha, file.stat().st_size, "image/png")
            rid = publish_file(self.db, a, file)
            self.assertEqual(self.client.delete("/api/posts/913").status_code, 200)
            put(active, file, "image/png")
            finish_upload(self.db, b, active)
            collect_replica(self.db, rid)
            self.assertEqual(record_bytes(self.db, b), file.read_bytes())

    def test_fingerprints_survive_restore_without_content_or_raw_urls(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "same.png"
            Image.new("RGB", (7, 5)).save(file)
            ingest_page(self.db, {"posts": [self.with_media("913")]})
            publish_file(self.db, self.variant("913"), file)
            export_bundle(self.db, root / "before.zip")
            self.assertEqual(self.client.delete("/api/posts/913").status_code, 200)
            decision = (journal_dir() / "913").read_text()
            self.assertIn(hashlib.sha256(file.read_bytes()).hexdigest(), decision)
            self.assertIn("999", decision)
            self.assertNotIn("private-info", decision)
            self.assertNotIn("twimg", decision)
            self.assertNotIn("archive", decision)
            export_bundle(self.db, root / "after.zip")
            self.assertEqual(self.client.delete("/api/posts/913").status_code, 200)
            self.assertEqual((journal_dir() / "913").read_text(), decision)
            self.db.rollback()
            restore_bundle(self.db, root / "before.zip", journal_dir())
            row = self.db.execute("SELECT fingerprints FROM exclusions WHERE post_id='913'").fetchone()
            self.assertEqual(row["fingerprints"], json.loads(decision)["fingerprints"])
            self.assertEqual(self.client.get("/api/posts/913").status_code, 404)
            self.assertEqual(ingest_page(self.db, {"posts": [self.with_media("913")]})["saved"], 0)
            # The backup also carries the decision if restored to a new machine.
            self.db.rollback()
            (journal_dir() / "913").unlink()
            restore_bundle(self.db, root / "after.zip", journal_dir())
            self.assertEqual((journal_dir() / "913").read_text(), decision)
            self.assertEqual(ingest_page(self.db, {"posts": [self.with_media("913")]})["saved"], 0)

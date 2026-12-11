import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import test_organize
from PIL import Image

from worker.ingest import ingest_page
from worker.media import publish_file


class DeletionRequestTest(unittest.TestCase):
    setUp = test_organize.OrganizeTest.setUp

    def test_shared_file_preview_retries_and_cleanup(self):
        with TemporaryDirectory() as tmp:
            file = Path(tmp) / "same.png"
            Image.new("RGB", (2, 3)).save(file)
            for pid in ["987", "988"]:
                ingest_page(
                    self.db, {"posts": [{"id": pid, "text": "image", "media": [{"kind": "image"}]}]}
                )
                vid = self.db.execute(
                    "SELECT variant_id FROM post_versions JOIN media_slots ON post_version_id=version_id JOIN media_variants USING(slot_id) WHERE post_id=%s",
                    (pid,),
                ).fetchone()["variant_id"]
                publish_file(self.db, vid, file)
            preview = self.client.get("/api/posts/987/deletion-preview")
            self.assertEqual(preview.json["sharedObjects"], 1)
            self.assertEqual(preview.json["reclaimableBytes"], 0)
            body = {"post_ids": ["987", "988"], "request_id": "07a756ad-24fa-4d57-b590-02bf48e15913"}
            response = self.client.post("/api/posts/batch-delete", json=body)
            self.assertEqual(response.status_code, 200)
            receipt = response.json
            self.assertEqual(receipt["reclaimableBytes"], file.stat().st_size)
            self.assertEqual(receipt["cleanup"], {"ready": 1})
            self.assertEqual(self.client.post("/api/posts/batch-delete", json=body).json, receipt)
            self.assertEqual(
                self.client.post(
                    "/api/posts/batch-delete", json={**body, "post_ids": ["987"]}
                ).status_code,
                409,
            )
            self.db.execute("UPDATE jobs SET state='succeeded' WHERE job_type='gc'")
            self.assertEqual(
                self.client.get("/api/deletion-operations/" + receipt["operationId"]).json["cleanup"],
                {"succeeded": 1},
            )
            self.assertEqual(self.client.delete("/api/exclusions/x/988").status_code, 200)
            self.assertEqual(self.client.get("/api/posts/988").status_code, 404)

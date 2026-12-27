import tempfile
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import test_api

from worker.export_jobs import reap_exports
from worker.ingest import exclude, ingest_page
from worker.jobs import LostLease, claim, handle_failure, process
from worker.journal import allow_future
from worker.portable import export_reader


class ExportJobTest(unittest.TestCase):
    def setUp(self):
        test_api.ApiTests.setUp(self)
        substitution = patch("worker.export_jobs.connect", return_value=nullcontext(self.db))
        substitution.start()
        self.addCleanup(substitution.stop)

    def test_relative_directory_serves_the_existing_zip_and_byte_ranges(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("worker.export_jobs.ROOT", Path(tmp)),
            patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": ".state/xarchieve/exports"}),
        ):
            eid = self.client.post("/api/accounts/999/exports", json={}).json["id"]
            process(self.db, claim(self.db, lane="export"))
            url = f"/api/exports/{eid}/file"
            saved = Path(tmp) / ".state/xarchieve/exports" / eid / "reading.zip"
            with self.client.get(url) as result:
                self.assertEqual(result.status_code, 200)
                self.assertEqual(result.mimetype, "application/zip")
                self.assertIn("attachment", result.headers["Content-Disposition"])
                self.assertEqual(result.data, saved.read_bytes())
                with ZipFile(BytesIO(result.data)) as archive:
                    self.assertIsNone(archive.testzip())
                    self.assertIn("index.html", archive.namelist())
            with self.client.get(url, headers={"Range": "bytes=0-1"}) as part:
                self.assertEqual((part.status_code, part.data), (206, b"PK"))
            with patch("worker.export_jobs.send_file", side_effect=FileNotFoundError):
                self.assertEqual(self.client.get(url).status_code, 410)
            reap_exports(self.db)

    def test_export_history_is_paginated_and_separate_from_live_queue(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/999/exports"
            first = self.client.post(path, json={}).json
            process(self.db, claim(self.db, lane="export"))
            second = self.client.post(path, json={}).json
            page = self.client.get("/api/exports?limit=1").json
            self.assertEqual(page["exports"][0]["id"], second["id"])
            self.assertEqual(page["exports"][0]["author"]["id"], "999")
            self.assertEqual(page["nextCursor"], second["id"])
            older = self.client.get("/api/exports?cursor=" + page["nextCursor"]).json
            self.assertEqual(older["exports"][0]["id"], first["id"])
            self.assertIsNone(older["nextCursor"])
            self.assertEqual(self.client.get("/api/exports?group=history").json, older)
            pending = self.client.get("/api/exports?group=active").json["exports"]
            self.assertEqual([j["state"] for j in pending], ["queued"])
            for invalid in ("limit=0", "limit=101", "cursor=x", "group=invalid"):
                self.assertEqual(self.client.get("/api/exports?" + invalid).status_code, 400)
            exclude(self.db, "912")
            self.assertEqual(self.client.get("/api/exports?group=history").json["exports"][0]["state"], "revoked")

    def test_queued_reading_copy_is_revoked_after_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/999/exports"
            asked = self.client.post(path, json={})
            self.assertEqual(asked.status_code, 202)
            status = "/api/exports/" + asked.json["id"]
            self.assertEqual(self.client.post(path, json={}).json, asked.json)
            self.assertEqual(self.client.get(status + "/file").status_code, 409)
            job = claim(self.db)
            process(self.db, job)
            self.assertEqual(self.client.get(status).json["state"], "succeeded")
            download = self.client.get(status + "/file")
            try:
                self.assertEqual(download.status_code, 200)
                self.assertEqual(download.data[:2], b"PK")
            finally:
                download.close()
            with self.assertRaises(LostLease), patch("worker.export_jobs.export_reader") as build:
                process(self.db, job)
            build.assert_not_called()
            exclude(self.db, "932")
            self.assertEqual(self.client.get(status).json["state"], "succeeded")
            with self.client.get(status + "/file") as still_live:
                self.assertEqual(still_live.status_code, 200)
                self.assertIn("private", still_live.headers["Cache-Control"])
            exclude(self.db, "912")
            self.assertEqual(self.client.get(status + "/file").status_code, 410)
            reap_exports(self.db)
            self.assertEqual(list(Path(tmp).glob("*/reading.zip")), [])

    def test_expiry_cleanup_and_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/testfolio/exports"
            first = self.client.post(path, json={}).json
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get(path).json["export"]["events"], 1)
            self.db.execute(
                "UPDATE reading_exports SET expires_at=clock_timestamp()-interval '1 second' WHERE export_id=%s",
                (first["id"],),
            )
            self.assertEqual(self.client.get(path).json["export"]["state"], "expired")
            self.assertEqual(self.client.get(f"/api/exports/{first['id']}/file").status_code, 410)
            reap_exports(self.db)
            self.assertFalse((Path(tmp) / first["id"]).exists())
            second = self.client.post(path, json={}).json
            self.assertNotEqual(second["id"], first["id"])
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get(path).json["export"]["state"], "succeeded")

    def test_failed_attempt_is_cleaned_and_retry_recovers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/999/exports"
            asked = self.client.post(path, json={}).json
            job = claim(self.db)

            def broken(db, destination, account, **kwargs):
                destination.write_bytes(b"partial")
                raise ValueError("cannot verify media")

            with patch("worker.export_jobs.export_reader", side_effect=broken):
                with self.assertRaises(ValueError) as failure:
                    process(self.db, job)
            handle_failure(self.db, job, failure.exception)
            self.assertFalse((Path(tmp) / asked["id"]).exists())
            self.assertEqual(self.client.get(path).json["export"]["state"], "failed")
            reap_exports(self.db)

            def cleaned():
                return self.db.execute(
                    "SELECT cleaned_at FROM reading_exports WHERE export_id=%s", (asked["id"],)
                ).fetchone()["cleaned_at"]

            self.assertIsNotNone(cleaned())
            self.assertEqual(
                self.client.post(f"/api/jobs/{job['job_id']}/retry", json={}).status_code, 200
            )
            self.assertIsNone(cleaned())
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get(path).json["export"]["state"], "succeeded")

    def test_deletion_and_reimport_after_bytes_written_prevent_publication(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/999/exports"
            asked = self.client.post(path, json={}).json

            def raced(db, destination, account, **kwargs):
                result = export_reader(db, destination, account, **kwargs)
                exclude(db, "912")
                self.assertTrue(allow_future(db, "912"))
                ingest_page(db, {"posts": [{**self.post, "text": "new version"}]})
                return result

            with patch("worker.export_jobs.export_reader", side_effect=raced):
                process(self.db, claim(self.db))
            self.assertEqual(self.client.get(path).json["export"]["state"], "revoked")
            self.assertEqual(self.client.get(f"/api/exports/{asked['id']}/file").status_code, 410)
            reap_exports(self.db)
            self.assertFalse((Path(tmp) / asked["id"]).exists())
            fresh = self.client.post(path, json={}).json
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get("/api/exports/" + fresh["id"]).json["state"], "succeeded")

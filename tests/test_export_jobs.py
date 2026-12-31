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

    def test_budget_is_read_on_demand_only_by_a_signed_in_cloud_admin(self):
        url = "/api/exports/usage"
        with (patch.dict("os.environ", ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_STORAGE="r2",
                         ARCHIVE_EXPORT_MODE="worker", ARCHIVE_EXPORT_DAY_CALLS="360"),
              patch("worker.site_auth.current_user") as who):
            who.return_value = {"role":"user","id":2,"canExport":True}
            self.assertEqual(self.client.get(url).status_code, 403)
            self.assertNotIn("cloudUsage", self.client.get("/api/exports").json)
            who.return_value = {"role":"admin","id":1}
            with patch("worker.export_budget.report", side_effect=AssertionError("eager read")):
                self.assertTrue(self.client.get("/api/exports").json["cloudUsage"])
            self.db.execute("DELETE FROM reading_export_usage")
            self.db.execute("""INSERT INTO reading_export_usage
                SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date, 1234, 3, 27, 23""")
            data = self.client.get(url).json
            self.assertEqual(data["dayCalls"], {"used":3,"limit":360})
            self.assertEqual(data["monthBytes"], {"used":1234,"limit":10*1024**3})
            self.assertEqual(data["monthReads"]["used"], 23)
            self.assertEqual(data["monthWrites"]["used"], 27)
            self.assertEqual(data["monthCalls"]["used"], 3)
            with patch.dict("os.environ", ARCHIVE_EXPORT_MODE="server"):
                self.assertEqual(self.client.get(url).status_code,404)
                self.assertNotIn("cloudUsage", self.client.get("/api/exports").json)

    def test_explicit_authorization_is_required_and_batch_is_atomic(self):
        for data in ({}, {"confirm": False}, {"confirm": 1}, {"confirm": "true"}, {"confirm": True, "any": 1}):
            self.assertEqual(self.client.post("/api/accounts/999/exports", json=data).status_code, 400)
        for ids in ([], None, ["999", False], "999", ["999"] * 21):
            self.assertEqual(self.client.post("/api/exports", json={"confirm": True, "accounts": ids}).status_code, 400)
        data = {"confirm": True, "accounts": ["999", "777"]}
        self.assertEqual(self.client.post("/api/exports", json=data).status_code, 404)
        self.assertFalse(self.db.execute("SELECT FROM reading_exports").fetchall())
        ingest_page(self.db, {"posts": [{**self.post, "id": "52", "author": {"id": "777", "handle": "beta"}}]})
        data["accounts"] += ["999"]
        jobs = self.client.post("/api/exports", json=data).json["exports"]
        self.assertEqual([row["accountId"] for row in jobs], ["999", "777"])
        self.assertEqual(jobs, self.client.post("/api/exports", json=data).json["exports"])
        self.assertEqual(self.db.execute("SELECT count(*) AS n FROM reading_exports").fetchone()["n"], 2)

    def test_private_member_packages_recheck_visibility_and_only_admin_can_force_regeneration(self):
        path = "/api/accounts/999/exports"
        ingest_page(self.db, {"posts": [{**self.post, "id": "913", "text": "not for this user"}]})
        users = [self.db.execute(
            """INSERT INTO site_users(username,password_hash,can_export) VALUES (%s,'_',true) RETURNING id""",
            (username,),
        ).fetchone()["id"] for username in ("alpha", "beta")]
        for uid in users:
            self.db.execute("INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','testfolio','999')",
                            (uid,))
        self.db.execute("INSERT INTO site_marks(owner_id,post_id,hidden) VALUES (%s,'913',true)", (users[0],))
        with (tempfile.TemporaryDirectory() as tmp,
              patch.dict("os.environ", ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_EXPORT_DIR=tmp),
              patch("worker.site_auth.current_user") as who):
            who.return_value = {"role": "user", "id": users[0], "canExport": False}
            self.assertEqual(self.client.post(path, json={"confirm": True}).status_code, 403)
            who.return_value["canExport"] = True
            req = self.client.post(path, json={"confirm": True})
            self.assertEqual(req.status_code, 202, req.json)
            eid = req.json["id"]
            process(self.db, claim(self.db, lane="export"))
            url = f"/api/exports/{eid}/file"
            with self.client.get(url) as response, ZipFile(BytesIO(response.data)) as z:
                self.assertNotIn(b"not for this user", z.read("events.jsonl"))
                self.assertIn(b"archive", z.read("events.jsonl"))
            self.assertEqual(self.client.post(path, json={"confirm": True}).json["id"], eid)
            self.assertEqual(self.client.post(path, json={"confirm": True, "regenerate": True}).status_code, 403)
            who.return_value["id"] = users[1]
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertIsNone(self.client.get(path).json["export"])
            self.assertEqual(self.client.get("/api/exports").json["exports"], [])
            who.return_value["id"] = users[0]
            self.db.execute("INSERT INTO protected_authors(user_id,handle) VALUES ('999','testfolio')")
            self.assertIn(self.client.get(url).status_code, (404, 410))
            self.assertEqual(self.client.post(path, json={"confirm": True}).status_code, 404)

    def test_member_hiding_an_attachment_revokes_only_their_package(self):
        ingest_page(self.db, {"posts": [{**self.post, "id": "933", "media":[{"kind":"image"}]}]})
        user = self.db.execute(
            "INSERT INTO site_users(username,password_hash,can_export) VALUES ('abcde','_',true) RETURNING id"
        ).fetchone()["id"]
        self.db.execute("INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','testfolio','999')",
                        (user,))
        vid=self.db.execute("""SELECT variant_id FROM media_variants JOIN media_slots USING(slot_id)
                                JOIN post_versions ON post_version_id=version_id WHERE post_id='933'""").fetchone()["variant_id"]
        path="/api/accounts/999/exports"
        with (tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ",ARCHIVE_REQUIRE_LOGIN="1", ARCHIVE_EXPORT_DIR=tmp),
              patch("worker.site_auth.current_user") as who):
            admin={"role":"admin","id":user+20}
            who.return_value=admin
            old=self.client.post(path,json={"confirm":True}).json["id"]
            process(self.db,claim(self.db,lane="export"))
            who.return_value={"role":"user","id":user,"canExport":True,"canDeleteMedia":True}
            own=self.client.post(path,json={"confirm":True}).json["id"]
            process(self.db,claim(self.db,lane="export"))
            self.assertEqual(self.client.delete(f"/api/media/{vid}").status_code,200)
            self.assertEqual(self.client.get(f"/api/exports/{own}/file").status_code,410)
            self.assertNotEqual(self.client.post(path,json={"confirm":True}).json["id"],own)
            who.return_value=admin
            self.assertEqual(self.client.get(f"/api/exports/{old}").json["state"],"succeeded")

    def test_relative_directory_serves_the_existing_zip_and_byte_ranges(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("worker.export_jobs.ROOT", Path(tmp)),
            patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": ".state/xarchive/exports"}),
        ):
            eid = self.client.post("/api/accounts/999/exports", json={"confirm": True}).json["id"]
            process(self.db, claim(self.db, lane="export"))
            url = f"/api/exports/{eid}/file"
            saved = Path(tmp) / ".state/xarchive/exports" / eid / "reading.zip"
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
            first = self.client.post(path, json={"confirm": True}).json
            process(self.db, claim(self.db, lane="export"))
            with (patch.dict("os.environ", ARCHIVE_REQUIRE_LOGIN="1"),
                  patch("worker.site_auth.current_user", return_value={"role": "admin", "id": 3})):
                second = self.client.post(path, json={"confirm": True, "regenerate": True}).json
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
            asked = self.client.post(path, json={"confirm": True})
            self.assertEqual(asked.status_code, 202)
            status = "/api/exports/" + asked.json["id"]
            self.assertEqual(self.client.post(path, json={"confirm": True}).json, asked.json)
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
            first = self.client.post(path, json={"confirm": True}).json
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
            second = self.client.post(path, json={"confirm": True}).json
            self.assertNotEqual(second["id"], first["id"])
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get(path).json["export"]["state"], "succeeded")

    def test_failed_attempt_is_cleaned_and_retry_recovers(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/999/exports"
            asked = self.client.post(path, json={"confirm": True}).json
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
            retry = f"/api/jobs/{job['job_id']}/retry"
            for payload in ({}, {"confirm": 1}, {"confirm": False}, {"confirm": "yes"}):
                self.assertEqual(self.client.post(retry, json=payload).status_code, 409)
                self.assertIsNotNone(cleaned())
                self.assertIsNone(claim(self.db, lane="export"))
            self.assertEqual(self.client.post(retry, json={"confirm": True}).status_code, 200)
            self.assertIsNone(cleaned())
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get(path).json["export"]["state"], "succeeded")

    def test_deletion_and_reimport_after_bytes_written_prevent_publication(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict("os.environ", {"ARCHIVE_EXPORT_DIR": tmp}):
            path = "/api/accounts/999/exports"
            asked = self.client.post(path, json={"confirm": True}).json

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
            fresh = self.client.post(path, json={"confirm": True}).json
            process(self.db, claim(self.db))
            self.assertEqual(self.client.get("/api/exports/" + fresh["id"]).json["state"], "succeeded")

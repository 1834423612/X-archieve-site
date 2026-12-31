"""Private offline bundles. Never contact a real bucket or site."""

import os
import tempfile
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import patch
from zipfile import ZipFile

import test_api
from botocore.exceptions import ClientError

from worker import export_jobs, jobs, r2_audit
from worker.ingest import exclude


class ExportR2Test(unittest.TestCase):
    def setUp(self):
        test_api.ApiTests.setUp(self)
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(
            patch.dict(
                os.environ,
                ARCHIVE_STORAGE="r2",
                ARCHIVE_EXPORT_MODE="server",
                R2_BUCKET="example",
                R2_READ_MODE="direct",
                ARCHIVE_EXPORT_DIR=str(self.folder),
            )
        )
        self.enterContext(
            patch.object(export_jobs, "connect", return_value=nullcontext(self.db))
        )
        self.client_r2 = self.enterContext(
            patch("worker.export_storage.bucket_client")
        ).return_value
        self.client_r2.upload_file.side_effect = self.upload
        self.client_r2.generate_presigned_url.return_value = (
            "https://example.invalid/signed"
        )
        self.eid = self.client.post("/api/accounts/999/exports", json={"confirm": True}).json["id"]
        self.url = f"/api/exports/{self.eid}"

    def upload(self, file, bucket, key, **kwargs):
        self.assertEqual(bucket, "example")
        self.assertRegex(key, "^offline-packages/" + self.eid + r"/[0-9a-f]{32}\.zip$")
        self.key = key
        self.data = Path(file).read_bytes()
        self.assertEqual(kwargs["ExtraArgs"]["ContentType"], "application/zip")
        self.assertEqual(kwargs["ExtraArgs"]["CacheControl"], "private, no-store")
        self.assertIn("attachment", kwargs["ExtraArgs"]["ContentDisposition"])
        self.client_r2.head_object.return_value = {"ContentLength": len(self.data)}

    def build(self):
        jobs.process(self.db, jobs.claim(self.db, lane="export"))

    def test_cloud_mode_is_fail_closed_on_quota_and_missing_configuration(self):
        from worker.export_budget import PackError

        with patch.dict(os.environ, ARCHIVE_EXPORT_MODE="worker"), patch(
            "worker.export_pack.assemble",side_effect=PackError("export_daily_calls")
        ):
            job = jobs.claim(self.db,lane="export")
            with self.assertRaisesRegex(PackError,"export_daily_calls") as failure:
                jobs.process(self.db,job)
            jobs.handle_failure(self.db,job,failure.exception)
        status=self.client.get(self.url).json
        self.assertEqual((status["state"],status["error"]),("failed","export_daily_calls"))
        self.assertFalse(self.client_r2.method_calls)
        self.assertFalse((self.folder/self.eid).exists())

    def test_exhausted_cloud_budget_stops_before_building_even_the_local_manifest(self):
        from worker.export_budget import PackError

        with (
            patch.dict(os.environ, ARCHIVE_EXPORT_MODE="worker", ARCHIVE_EXPORT_MONTH_BYTES="0"),
            patch("worker.export_jobs.export_reader") as reader,
            patch("worker.export_pack.assemble") as remote,
        ):
            with self.assertRaisesRegex(PackError, "export_month_bytes"):
                self.build()
            reader.assert_not_called()
            remote.assert_not_called()
            self.assertFalse(self.client_r2.method_calls)

    def test_r2_defaults_to_remote_only_and_keeps_existing_download_contract(self):
        def assemble(eid,path,account_id,refs,validate_lease,*,reserve):
            self.assertEqual(str(eid),self.eid)
            self.assertTrue(path.name.endswith(".tmp"))
            self.assertEqual(account_id,"999")
            self.assertEqual(refs,{})
            validate_lease()
            return "example","offline-packages/"+self.eid+"/"+"4"*32+".zip",2048

        del os.environ["ARCHIVE_EXPORT_MODE"]
        with patch("worker.export_pack.assemble",side_effect=assemble) as remote:
            self.build()
        remote.assert_called_once()
        self.assertFalse(self.client_r2.method_calls)
        self.assertEqual(self.client.get(self.url).json["bytes"],2048)
        self.assertEqual(self.client.get(self.url+"/file").status_code,307)
        self.assertFalse((self.folder/self.eid).exists())

    def test_r2_upload_direct_download_and_no_status_poll_bucket_io(self):
        with patch.dict(os.environ, ARCHIVE_EXPORT_TTL_SECONDS="172800"):
            self.build()
        with ZipFile(BytesIO(self.data)) as archive:
            self.assertIsNone(archive.testzip())
            self.assertIn("index.html", archive.namelist())
        self.assertFalse((self.folder / self.eid).exists())
        self.client_r2.reset_mock()
        self.assertEqual(self.client.get(self.url).json["state"], "succeeded")
        self.assertNotIn(
            self.key, self.client.get("/api/exports").get_data(as_text=True)
        )
        self.assertFalse(self.client_r2.method_calls)
        seconds = self.db.execute(
            "SELECT extract(epoch FROM expires_at-clock_timestamp()) AS n FROM reading_exports"
        ).fetchone()["n"]
        self.assertTrue(86000 < seconds <= 86400)
        head = self.client.head(self.url + "/file")
        self.assertEqual(
            (head.status_code, head.mimetype, head.content_length),
            (200, "application/zip", len(self.data)),
        )
        self.client_r2.head_object.assert_called_once_with(
            Bucket="example", Key=self.key
        )
        self.db.execute(
            "UPDATE reading_exports SET expires_at=clock_timestamp()+interval '30 seconds'"
        )
        response = self.client.get(self.url + "/file")
        self.assertEqual(response.status_code, 307)
        self.assertEqual(response.location, "https://example.invalid/signed")
        self.assertIn("no-store", response.cache_control)
        signed = self.client_r2.generate_presigned_url.call_args.kwargs
        self.assertEqual(signed["Params"], {"Bucket": "example", "Key": self.key})
        self.assertTrue(0 < signed["ExpiresIn"] <= 30)
        self.client_r2.get_object.assert_not_called()
        report = r2_audit._compare(
            {}, {self.key: (10, False), self.key + "x": (21, False)}, {}
        )
        self.assertEqual(report["offlinePackages"], {"count": 1, "bytes": 10})
        self.assertEqual(report["unknown"]["count"], 1)

    def test_proxy_range_and_bucket_mismatch(self):
        self.build()
        self.client_r2.reset_mock()
        with patch.dict(os.environ, R2_BUCKET="wrong"):
            self.assertEqual(self.client.get(self.url + "/file").status_code, 503)
        self.assertFalse(self.client_r2.method_calls)
        with patch.dict(os.environ, R2_READ_MODE="proxy"):
            stream = BytesIO(self.data[:2])
            self.client_r2.get_object.return_value = {"Body": stream}
            with self.client.get(
                self.url + "/file", headers={"Range": "bytes=0-1"}
            ) as part:
                self.assertEqual((part.status_code, part.data), (206, b"PK"))
                self.assertIn("attachment", part.headers["Content-Disposition"])
            self.assertTrue(stream.closed)
            self.client_r2.get_object.assert_called_once_with(
                Bucket="example", Key=self.key, Range="bytes=0-1"
            )
            self.client_r2.generate_presigned_url.assert_not_called()
        self.client_r2.head_object.side_effect = ClientError(
            {
                "Error": {"Code": "NoSuchKey"},
                "ResponseMetadata": {"HTTPStatusCode": 404},
            },
            "HeadObject",
        )
        self.assertEqual(self.client.head(self.url + "/file").status_code, 410)

    def test_failed_verification_does_not_publish_or_leave_local_payload(self):
        self.client_r2.head_object.side_effect = lambda **kwargs: {"ContentLength": 0}
        with self.assertRaises(ValueError):
            self.build()
        self.assertFalse((self.folder / self.eid).exists())
        self.client_r2.delete_object.assert_called_once_with(
            Bucket="example", Key=self.key
        )
        self.assertNotEqual(self.client.get(self.url).json["state"], "succeeded")

    def test_revocation_cleanup_retries_then_forgets_closed_job(self):
        self.build()
        exclude(self.db, "912")
        self.assertEqual(self.client.get(self.url + "/file").status_code, 410)
        self.client_r2.generate_presigned_url.assert_not_called()
        export_jobs.reap_exports(self.db)
        self.client_r2.delete_objects.side_effect = [
            OSError("unavailable"),
            {"Deleted": [{"Key": self.key}]},
        ]
        export_jobs.reap_export_objects()
        self.assertEqual(
            self.db.execute("SELECT r2_key FROM reading_exports").fetchone()["r2_key"],
            self.key,
        )
        export_jobs.reap_export_objects()
        self.assertEqual(self.client.get(self.url).json["state"], "revoked")
        self.db.execute(
            "UPDATE reading_exports SET cleaned_at=now()-interval '25 hours'"
        )
        export_jobs.reap_exports(self.db)
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get("/api/exports").json["exports"], [])
        self.assertIsNone(
            self.db.execute(
                "SELECT 1 FROM jobs WHERE job_type='reading_export'"
            ).fetchone()
        )

    def test_expiry_blocks_immediately_then_lifecycle_gets_a_day_before_safety_cleanup(
        self,
    ):
        self.build()
        self.db.execute("""UPDATE reading_exports SET created_at=now()-interval '25 hours',
                           expires_at=now()-interval '1 minute'""")
        self.assertEqual(self.client.get(self.url + "/file").status_code, 410)
        export_jobs.reap_exports(self.db)
        export_jobs.reap_export_objects()
        self.client_r2.delete_objects.assert_not_called()
        self.assertEqual(self.client.get(self.url).json["state"], "expired")
        self.db.execute(
            "UPDATE reading_exports SET cleaned_at=now()-interval '25 hours'"
        )
        self.client_r2.delete_objects.return_value = {"Deleted": [{"Key": self.key}]}
        export_jobs.reap_export_objects()
        self.client_r2.delete_objects.assert_called_once_with(
            Bucket="example", Delete={"Objects": [{"Key": self.key}]}
        )
        export_jobs.reap_exports(self.db)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_preexisting_local_export_stays_local_after_storage_mode_changes(self):
        with patch.dict(os.environ, ARCHIVE_STORAGE="local"):
            self.build()
        with self.client.get(self.url + "/file") as response:
            self.assertEqual((response.status_code, response.data[:2]), (200, b"PK"))
        self.assertFalse(self.client_r2.method_calls)

    def test_login_and_role_are_checked_before_each_signed_link(self):
        self.build()
        self.client_r2.reset_mock()
        with (
            patch.dict(os.environ, ARCHIVE_REQUIRE_LOGIN="1"),
            patch("worker.site_auth.current_user") as who,
        ):
            for member, expected in [(None, 401), ({"role": "user", "id": 1}, 403)]:
                who.return_value = member
                self.assertEqual(
                    self.client.head(self.url + "/file").status_code, expected
                )
                self.assertEqual(
                    self.client.get(self.url + "/file").status_code, expected
                )
            self.assertFalse(self.client_r2.method_calls)
            who.return_value = {"role": "admin", "id": 2}
            self.assertEqual(self.client.get(self.url + "/file").status_code, 307)
            self.client_r2.generate_presigned_url.assert_called_once()

    def test_revocation_during_upload_does_not_expose_a_verified_object(self):
        def raced(*args, **kwargs):
            self.upload(*args, **kwargs)
            exclude(self.db, "912")

        self.client_r2.upload_file.side_effect = raced
        self.build()
        self.assertEqual(self.client.get(self.url).json["state"], "revoked")
        self.assertEqual(self.client.get(self.url + "/file").status_code, 410)
        self.client_r2.generate_presigned_url.assert_not_called()

    def test_short_ttl_early_purge_and_unrelated_response_are_fenced(self):
        with patch.dict(os.environ, ARCHIVE_EXPORT_TTL_SECONDS="120"):
            self.build()
        self.db.execute(
            "UPDATE reading_exports SET expires_at=clock_timestamp()-interval '1 minute'"
        )
        export_jobs.reap_exports(self.db)
        self.client_r2.delete_objects.return_value = {
            "Deleted": [{"Key": "something-else"}],
            "Errors": [{"Key": self.key, "Code": "AccessDenied"}],
        }
        export_jobs.reap_export_objects()
        self.client_r2.delete_objects.assert_called_once()
        self.assertEqual(
            self.db.execute("SELECT r2_key FROM reading_exports").fetchone()["r2_key"],
            self.key,
        )

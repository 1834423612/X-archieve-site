"""Bounded maintenance only for the random R2 staging namespace."""
from datetime import UTC, datetime, timedelta
from unittest import TestCase
from unittest.mock import MagicMock

from worker import r2_staging as staging


class Cleanup(TestCase):
    def setUp(self):
        self.s3 = MagicMock()
        self.now = datetime.now(UTC)
        self.old = self.now - timedelta(hours=25)
        self.bucket = "test"
        self.key = "__xmedia_tmp/" + "1" * 32
        self.version = {"Key": self.key, "LastModified": self.old, "ETag": "abc", "Size": 9}
        self.ticket = {"Key": self.key, "Initiated": self.old, "UploadId": "a"}
        self.s3.head_object.return_value = {"LastModified": self.old, "ETag": "abc", "ContentLength": 9}
        self.s3.list_parts.return_value = {"Parts": [{"LastModified": self.old, "Size": 7}]}

    def sweep(self, apply=False):
        return staging.review(self.s3, self.bucket, self.now, [self.version], [self.ticket], apply=apply)

    def test_audit_does_not_delete_and_totals_are_unambiguous(self):
        stats = self.sweep()
        self.assertEqual((stats["idle_uploads"], stats["idle_objects"], stats["idle_bytes"]), (1, 1, 16))
        self.s3.delete_object.assert_not_called()
        self.s3.abort_multipart_upload.assert_not_called()

    def test_only_exact_idle_keys_and_tickets_are_removed(self):
        self.s3.list_parts.return_value = {"Parts": []}
        stats = self.sweep(True)
        self.assertEqual((stats["aborted"], stats["deleted"]), (1, 1))
        self.s3.delete_object.assert_called_once_with(Bucket="test", Key=self.key)
        self.s3.abort_multipart_upload.assert_called_once_with(Bucket="test", Key=self.key, UploadId="a")

    def test_fresh_part_changed_version_or_incomplete_response_excluded(self):
        self.s3.head_object.return_value["ETag"] = "changed"
        for result in ({"Parts": [{"LastModified": self.now, "Size": 3}]},
                       {"IsTruncated": True}, {"Parts": [{}]}):
            with self.subTest(result=result):
                self.s3.list_parts.return_value = result
                self.sweep(True)
        self.s3.delete_object.assert_not_called()
        self.s3.abort_multipart_upload.assert_not_called()

    def test_head_can_truncate_list_milliseconds_without_weakening_the_cutoff(self):
        stamp = self.old.replace(microsecond=372000)
        self.version["LastModified"] = stamp
        self.s3.head_object.return_value["LastModified"] = stamp.replace(microsecond=0)
        self.assertEqual(self.sweep(True)["deleted"], 1)
        self.s3.delete_object.reset_mock()
        self.now = stamp + timedelta(days=1)
        self.assertEqual(self.sweep(True)["recent_objects"], 1)
        self.now -= timedelta(milliseconds=10)
        self.assertEqual(self.sweep(True)["recent_objects"], 1)
        self.s3.delete_object.assert_not_called()

    def test_different_second_fraction_or_missing_metadata_still_blocks_removal(self):
        stamp = self.old.replace(microsecond=372000)
        self.version["LastModified"] = stamp
        for change in ({"LastModified": stamp + timedelta(milliseconds=1)},
                       {"LastModified": stamp.replace(microsecond=0) - timedelta(seconds=1)},
                       {"LastModified": None}, {"LastModified": stamp, "ContentLength": 90},
                       {"LastModified": stamp.replace(microsecond=0), "ETag": "another"}):
            with self.subTest(change=change):
                self.s3.head_object.return_value = {"ETag": "abc", "ContentLength": 9, **change}
                self.assertEqual(self.sweep(True)["changed"], 1)
        self.s3.delete_object.assert_not_called()

    def test_exact_age_or_invalid_prefix_not_eligible(self):
        for key in ("objects/media/file", "offline-packages/abc", self.key + "/a",
                    "__xmedia_tmp/xyz", self.key + "1", "tmp/" + "1" * 32, self.key):
            self.version["Key"] = self.ticket["Key"] = key
            if key == self.key:
                self.version["LastModified"] = self.ticket["Initiated"] = self.now - timedelta(hours=24)
            self.sweep(True)
        self.s3.head_object.assert_not_called()
        self.s3.list_parts.assert_not_called()
        self.s3.delete_object.assert_not_called()
        self.s3.abort_multipart_upload.assert_not_called()

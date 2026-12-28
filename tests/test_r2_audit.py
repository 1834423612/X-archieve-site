import io
import json
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from unittest.mock import Mock, call, patch

from worker import cli, r2_audit
from worker.database import connect


def key(char, generation=1):
    return f"objects/{char * 2}/{char * 64}/{generation:032x}"


def item(path, size=10, **extra):
    return {"Key": path, "Size": size, **extra}


class R2AuditTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(
            patch.dict("os.environ", {"ARCHIVE_STORAGE": "r2", "R2_BUCKET": "private-test"})
        )
        self.enterContext(patch("worker.cli.migrate", side_effect=AssertionError("migration")))
        self.enterContext(
            patch("worker.cli.recover_exclusions", side_effect=AssertionError("replay"))
        )
        self.enterContext(patch("sys.argv", ["archive", "audit-r2"]))
        self.client = Mock(spec_set=["list_objects_v2", "close"])
        self.factory = self.enterContext(
            patch.object(r2_audit, "bucket_client", return_value=self.client)
        )

    def test_paginated_cli_only_lists_and_reports_stable_metadata(self):
        sha = "a" * 64
        rows = {
            key("a"): r2_audit.Replica(1, sha, 10, "verified", False, True),
            key("b"): r2_audit.Replica(2, "b" * 64, 7, "verified", False, False),
            key("a", 2): r2_audit.Replica(3, sha, 10, "verified", True, True),
            key("c"): r2_audit.Replica(4, "c" * 64, 10, "pending", False, False),
            key("d"): r2_audit.Replica(5, "d" * 64, 13, "verified", False, True),
            key("e"): r2_audit.Replica(6, "f" * 64, 6, "stored", False, False),
            key("f"): r2_audit.Replica(7, "f" * 64, 6, "pending", False, False),
        }
        self.client.list_objects_v2.side_effect = [
            {
                "Contents": [item(key("a")), item(key("a", 2)), item(key("b"), 9)],
                "IsTruncated": True,
                "NextContinuationToken": "private-page",
            },
            {
                "Contents": [
                    item(key("c")),
                    item(key("e"), 6),
                    item(key("9"), 3),
                    item("private-unrelated", 2),
                ],
                "IsTruncated": False,
            },
        ]
        out = io.StringIO()
        with (
            patch.object(r2_audit, "_snapshot", return_value=rows) as snapshots,
            redirect_stdout(out),
        ):
            cli.main()
        self.assertEqual(snapshots.call_count, 2)
        self.assertEqual(
            self.client.list_objects_v2.call_args_list,
            [
                call(Bucket="private-test", MaxKeys=1000),
                call(Bucket="private-test", MaxKeys=1000, ContinuationToken="private-page"),
            ],
        )
        result = json.loads(out.getvalue())
        self.assertNotIn("private", out.getvalue())
        self.assertNotIn(sha, out.getvalue())
        self.assertNotIn("objects/", out.getvalue())
        self.assertEqual(result["pages"], 2)
        self.assertEqual(result["duplicateHashes"], 1)
        for category, count, size in [
            ("listed", 7, 50),
            ("registered", 7, 62),
            ("referenced", 1, 10),
            ("unreferenced", 1, 9),
            ("retired", 1, 10),
            ("pending", 1, 10),
            ("otherState", 1, 6),
            ("unknown", 2, 5),
            ("unknownCanonical", 1, 3),
            ("missing", 1, 13),
            ("notListedPending", 1, 6),
            ("sizeMismatch", 1, 9),
            ("pathMismatch", 1, 6),
            ("duplicateObjects", 2, 20),
            ("sameSizeHashExtras", 1, 10),
        ]:
            with self.subTest(category=category):
                self.assertEqual(result[category], {"count": count, "bytes": size})

    def test_only_exact_worker_stage_keys_are_temporary(self):
        listed = {
            "__xmedia_tmp/" + "b" * 32: (32, False),
            "__xmedia_tmp/unrecognized": (10, False),
            "__xmedia_tmp/" + "c" * 32: (4, True),
        }
        report = r2_audit._compare({}, listed, {})
        self.assertEqual(report["workerTemporary"], {"count": 1, "bytes": 32})
        self.assertEqual(report["unknown"], {"count": 1, "bytes": 10})
        self.assertEqual(report["changedDuringScan"], {"count": 1, "bytes": 4})

    def test_uploads_deletes_and_references_changed_during_listing_are_not_findings(self):
        old = r2_audit.Replica(1, "a" * 64, 10, "verified", False, True)
        updated = old._replace(referenced=False)
        before = {key("a"): old, key("a", 2): old}
        after = {key("a"): updated, key("a", 3): old}
        self.client.list_objects_v2.return_value = {
            "Contents": [
                item(key("a")),
                item(key("a", 2)),
                item(key("b"), LastModified=datetime.max.replace(tzinfo=UTC)),
            ],
            "IsTruncated": False,
        }
        with patch.object(r2_audit, "_snapshot", side_effect=[before, after]):
            result = r2_audit.audit_r2()
        for name in ("missing", "unknown", "referenced", "unreferenced", "duplicateObjects"):
            self.assertEqual(result[name]["count"], 0)
        self.assertEqual(result["changedDuringScan"], {"count": 3, "bytes": 30})
        self.assertEqual(result["changedNotListed"], {"count": 1, "bytes": 10})

    def test_bad_config_incomplete_listing_and_exceptions_do_not_expose_details(self):
        for config, response in [
            ({"ARCHIVE_STORAGE": "local"}, None),
            ({"R2_BUCKET": ""}, None),
            ({}, [{"IsTruncated": True}]),
            ({}, [{"IsTruncated": True, "NextContinuationToken": "private"}] * 2),
            ({}, [{"IsTruncated": False, "KeyCount": 1}]),
            ({}, [{"IsTruncated": False, "Contents": [item("private")] * 2}]),
            ({}, OSError("private-test/objects/private-key")),
        ]:
            self.factory.reset_mock()
            self.client.list_objects_v2.side_effect = response
            out = io.StringIO()
            with (
                self.subTest(config=config, response=response),
                patch.dict("os.environ", config),
                patch.object(r2_audit, "_snapshot", return_value={}) as snapshots,
                redirect_stdout(out),
                redirect_stderr(out),
            ):
                with self.assertRaises(SystemExit) as failed:
                    cli.main()
                self.assertNotIn("private", out.getvalue() + str(failed.exception))
                self.assertNotEqual(failed.exception.code, 0)
                if config:
                    self.factory.assert_not_called()
                    snapshots.assert_not_called()

    def test_empty_bucket_does_not_conflate_retired_and_missing_objects(self):
        row = r2_audit.Replica(1, "a" * 64, 10, "verified", False, True)
        rows = {key("a"): row, key("a", 2): row._replace(replica_id=2, retired=True)}
        self.client.list_objects_v2.return_value = {"IsTruncated": False, "KeyCount": 0}
        with patch.object(r2_audit, "_snapshot", return_value=rows):
            result = r2_audit.audit_r2()
        self.assertEqual(result["pages"], 1)
        self.assertEqual(result["listed"]["count"], 0)
        self.assertEqual(result["missing"], {"count": 1, "bytes": 10})
        self.assertEqual(result["notListedRetired"], {"count": 1, "bytes": 10})

    def test_duplicate_hash_is_only_a_path_hint_and_requires_the_right_prefix(self):
        self.client.list_objects_v2.return_value = {
            "IsTruncated": False,
            "Contents": [
                item(key("a")),
                item(key("a", 2), 12),
                item(key("a", 3).replace("/aa/", "/bb/")),
            ],
        }
        with patch.object(r2_audit, "_snapshot", return_value={}):
            result = r2_audit.audit_r2()
        self.assertEqual(result["unknown"]["count"], 3)
        self.assertEqual(result["unknownCanonical"], {"count": 2, "bytes": 22})
        self.assertEqual(result["duplicateObjects"], {"count": 2, "bytes": 22})
        self.assertEqual(result["sameSizeHashExtras"]["count"], 0)

    def test_snapshot_scopes_r2_references_and_closes_before_network(self):
        with connect() as db:
            sha = "a" * 64
            db.execute("INSERT INTO objects(sha256,size_bytes) VALUES (%s,10)", (sha,))
            db.execute(
                """INSERT INTO jobs(job_type,dedupe_key,object_sha256)
                VALUES ('hold','a',%s),('hold','b',%s)""",
                (sha, sha),
            )
            for backend, storage, generation in [
                ("r2", "private-test", 1),
                ("local", "private-test", 2),
                ("r2", "another", 3),
            ]:
                db.execute(
                    """INSERT INTO object_replicas(object_sha256,backend,storage_name,
                    location_key,state,stored_at,verified_at,verification_method)
                    VALUES (%s,%s,%s,%s,'verified',now(),now(),'sha256_readback')""",
                    (sha, backend, storage, key("a", generation)),
                )
            active = False

            @contextmanager
            def connection():
                nonlocal active
                active = True
                try:
                    yield db
                finally:
                    active = False

            def listing(**kwargs):
                self.assertFalse(active)
                return {"IsTruncated": False, "Contents": [item(key("a"))]}

            self.client.list_objects_v2.side_effect = listing
            with patch.object(r2_audit, "connect", side_effect=connection):
                result = r2_audit.audit_r2()
            self.assertEqual(result["registered"], {"count": 1, "bytes": 10})
            self.assertEqual(result["referenced"], result["registered"])
            db.rollback()

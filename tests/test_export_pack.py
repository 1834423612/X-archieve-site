"""Run the site planner, production Worker and R2 binding without network access."""

import base64
import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import unittest
import zipfile
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import uuid4

from test_edge_media import CONFIG

from worker import export_budget, export_pack
from worker.database import connect
from worker.portable import verify_reader

ROOT = Path(__file__).resolve().parents[1] / "cloudflare" / "ingest"


class Budget(unittest.TestCase):
    def test_global_daily_monthly_reservation_and_boundaries(self):
        # Keep quota changes inside this test's isolated transaction.
        db = self.enterContext(connect())
        self.addCleanup(db.rollback)
        self.enterContext(
            patch("worker.export_budget.connect", return_value=nullcontext(db))
        )
        db.execute("DELETE FROM reading_export_usage")
        start = export_budget.Usage(90, 400, 200, 9000)
        export_budget.reserve(start).check()
        with self.assertRaisesRegex(export_budget.PackError, "export_daily_calls"):
            export_budget.reserve(export_budget.Usage(1, 1, 2, 3))
        with (
            patch.dict(os.environ, ARCHIVE_EXPORT_DAY_CALLS="100000"),
            self.assertRaisesRegex(export_budget.PackError, "export_daily_calls"),
        ):
            export_budget.reserve(export_budget.Usage(1, 1, 2, 3))
        for usage, error in [
            ((10 * 1024**3, 0, 0, 0), "export_month_bytes"),
            ((1, 0, 4801, 0), "export_month_writes"),
            ((1, 0, 0, 11001), "export_month_reads"),
        ]:
            with self.assertRaisesRegex(export_budget.PackError, error):
                export_budget.reserve(export_budget.Usage(*usage))
        db.execute("UPDATE reading_export_usage SET calls=2500")
        with self.assertRaisesRegex(export_budget.PackError, "export_month_calls"):
            export_budget.reserve(export_budget.Usage(1, 1, 0, 0))
        self.assertEqual(
            db.execute("SELECT bytes FROM reading_export_usage").fetchone()["bytes"], 90
        )
        db.execute(
            "UPDATE reading_export_usage SET day=(day-date_part('day',day)::int)"
        )
        ticket = export_budget.reserve(start)
        with (
            patch("worker.export_budget.monotonic", return_value=ticket.deadline + 1),
            self.assertRaisesRegex(export_budget.PackError, "export_reset"),
        ):
            ticket.check()

    def test_reject_wrong_bucket_invalid_row_and_over_budget_before_opening_remote_clients(
        self,
    ):
        self.enterContext(patch.dict(os.environ, **CONFIG))
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "meta"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("index.html", "metadata")
        edge = self.enterContext(patch("worker.export_pack.edge_media.Client"))
        s3 = self.enterContext(patch("worker.export_pack.bucket_client"))
        refs = {}
        for i in range(6):
            digest = hashlib.sha256(str(i).encode()).hexdigest()
            name = "objects/" + digest + ".mp4"
            row = {
                "storage_name": CONFIG["R2_BUCKET"],
                "backend": "r2",
                "object_sha256": digest,
                "size_bytes": 1024**3,
                "provider_etag": None,
                "location_key": "objects/"
                + digest[:2]
                + "/"
                + digest
                + "/"
                + uuid4().hex,
            }
            refs[name] = row
        for key, bad in [
            ("storage_name", "other"),
            ("backend", "local"),
            ("location_key", "tmp/a"),
            ("size_bytes", -1),
        ]:
            with self.assertRaisesRegex(export_budget.PackError, "export_source"):
                export_pack.assemble(
                    uuid4(), path, "30", {name: {**row, key: bad}}, lambda: None
                )
        layout = export_pack.plan(CONFIG["R2_BUCKET"], path, refs)
        self.assertGreater(len(layout.steps), 1200)
        self.assertLess(layout.usage.calls, 130)
        self.assertLessEqual(max(layout.batches.values()), 10)
        with (
            patch.dict(os.environ, ARCHIVE_EXPORT_CHANNEL="0"),
            self.assertRaisesRegex(export_budget.PackError, "export_daily_calls"),
        ):
            export_pack.assemble(uuid4(), path, "30", refs, lambda: None)
        # ZIP64 offsets over 4 GiB, with just a hole on the local test volume.
        export_pack._finish_directory(path, layout, [101] * len(refs))
        with path.open("rb") as src, (path.parent / "sparse").open("w+b") as dst:
            dst.seek(layout.offset)
            shutil.copyfileobj(src, dst)
            dst.seek(0)
            with zipfile.ZipFile(dst) as z:
                self.assertEqual(z.read("index.html"), b"metadata")
                self.assertGreater(z.getinfo(name).header_offset, 2**32)
                self.assertEqual(len(z.infolist()), 7)
        edge.assert_not_called()
        s3.assert_not_called()


def encoded(data):
    return base64.b64encode(data).decode()


@unittest.skipUnless(
    shutil.which("node") and (ROOT / "node_modules/miniflare").is_dir(),
    "Run npm ci in cloudflare/ingest for the workerd integration test",
)
class OfflinePack(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, **CONFIG))
        tmp = str(self.root)
        self.proc = self.enterContext(
            subprocess.Popen(
                ["node", "test/pack-bridge.mjs"],
                cwd=ROOT,
                text=True,
                env={"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp},
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        )
        self.send(
            "init",
            bucket=CONFIG["R2_BUCKET"],
            token=CONFIG["ARCHIVE_MEDIA_WORKER_TOKEN"],
        )
        self.reserve = self.enterContext(
            patch("worker.export_pack.export_budget.reserve")
        )
        self.requests = self.enterContext(
            patch("worker.edge_media.urllib3.HTTPSConnectionPool")
        ).return_value.urlopen
        self.requests.side_effect = self.request
        self.channels = self.enterContext(
            patch("worker.edge_media.open_channel", side_effect=self.open_ws)
        )
        self.s3 = self.enterContext(
            patch("worker.export_pack.bucket_client")
        ).return_value
        self.s3.create_multipart_upload.side_effect = lambda Key, **kw: {
            "UploadId": self.send("start", key=Key)
        }
        self.s3.upload_part.side_effect = lambda Body, PartNumber, **kw: {
            "ETag": self.send("part", bytes=encoded(Body), n=PartNumber)
        }
        self.s3.head_object.side_effect = lambda Key, **kw: {
            "ContentLength": self.send("head", key=Key)
        }
        self.s3.put_object.side_effect = lambda Key, Body, **kw: {
            "ETag": self.send("put", key=Key, bytes=encoded(Body))
        }
        self.s3.delete_object.side_effect = lambda Key, **kw: self.send(
            "delete", key=Key
        )
        self.s3.abort_multipart_upload.side_effect = lambda **kw: self.send("abort")
        self.s3.complete_multipart_upload.side_effect = lambda MultipartUpload, **kw: (
            self.send(
                "finish",
                parts=[
                    {"partNumber": r["PartNumber"], "etag": r["ETag"].strip('"')}
                    for r in MultipartUpload["Parts"]
                ],
            )
        )
        self.refs = {}
        self.meta = self.root / "metadata.tmp"
        self.out = self.root / "copy.zip"

    def open_ws(self, host, token):
        self.send("open", token=token)
        ws = MagicMock()

        def send(packet):
            ws.recv.return_value = self.send("channel", bytes=packet)

        ws.send.side_effect = send
        ws.close.side_effect = lambda: self.send("close")
        return ws

    def send(self, op, **fields):
        print(json.dumps(dict(op=op, **fields)), file=self.proc.stdin, flush=True)
        return json.loads(self.proc.stdout.readline())

    def request(self, method, path, *, headers, body, **kwargs):
        self.assertEqual(path, "/v1/pack")
        self.assertLess(len(body), 16384)
        result = self.send(
            "worker",
            path=path,
            init={"method": method, "headers": headers, "body": body.decode()},
        )
        response = MagicMock(status=result["status"])
        response.read.return_value = result["body"].encode()
        return response

    def add(self, size, *, legacy=False):
        data = bytes([len(self.refs) % 251 + 1]) * size
        sha = hashlib.sha256(data).hexdigest()
        key = "objects/" + sha[:2] + "/" + sha + "/" + uuid4().hex
        etag = self.send("put", key=key, bytes=encoded(data))
        self.refs["objects/" + sha + ".jpg"] = {
            "backend": "r2",
            "storage_name": CONFIG["R2_BUCKET"],
            "location_key": key,
            "size_bytes": len(data),
            "object_sha256": sha,
            "provider_etag": None if legacy else etag,
        }

    def metadata(self, extra=0):
        files = {name: row["object_sha256"] for name, row in self.refs.items()}
        with zipfile.ZipFile(self.meta, "w") as z:
            for name in [
                "index.html",
                "reader.css",
                "reader.js",
                "events.jsonl",
                "data.js",
            ]:
                data = name.encode() + (bytes(extra) if name == "events.jsonl" else b"")
                files[name] = hashlib.sha256(data).hexdigest()
                z.writestr(name, data)
            z.writestr(
                "manifest.json",
                json.dumps(
                    {"files": files, "events": 1, "format": "xarchive-reader-v1"}
                ),
            )

    def roundtrip(self, extra=0):
        self.metadata(extra)
        eid = uuid4()
        bucket, key, size = export_pack.assemble(
            eid, self.meta, "30", self.refs, lambda: None
        )
        self.assertEqual(bucket, CONFIG["R2_BUCKET"])
        self.assertTrue(key.startswith("offline-packages/" + str(eid) + "/"))
        self.assertEqual(self.send("list"), [key])
        self.out.write_bytes(base64.b64decode(self.send("get", key=key)))
        self.assertEqual(self.out.stat().st_size, size)
        self.assertEqual(verify_reader(self.out)["verifiedFiles"], 5 + len(self.refs))
        self.reserve.assert_called_once()
        usage = self.reserve.call_args.args[0]
        self.assertEqual(
            self.requests.call_count + self.channels.call_count, usage.calls
        )
        self.assertGreaterEqual(usage.bytes, size)
        self.s3.get_object.assert_not_called()

    def test_scoped_reader_through_workerd_includes_shared_media_once_without_downloads(self):
        from PIL import Image

        from worker import export_access, media
        from worker.ingest import ingest_page
        from worker.portable import export_reader

        def upload(row, path, mime):
            self.assertEqual(mime, "image/png")
            self.send("put", key=row["location_key"], bytes=encoded(path.read_bytes()))

        picture = self.root / "sample.png"
        Image.new("RGB", (4, 6), (20, 144, 238)).save(picture)
        with (
            connect() as db,
            db.transaction(force_rollback=True),
            patch.dict(os.environ, ARCHIVE_INTENT_DIR=str(self.root)),
            patch("worker.media.put", side_effect=upload) as publication,
            patch("worker.portable.open_object", side_effect=AssertionError("unexpected media read")),
        ):
            owner = db.execute(
                """INSERT INTO site_users(username,password_hash,can_export)
                   VALUES ('reader','_',true) RETURNING id"""
            ).fetchone()["id"]
            author = {"id": "30", "handle": "shared", "name": "Shared author"}
            ingest_page(db, {"posts": [
                {"id": pid, "author": author, "text": text, "media": [{"kind": "image"}]}
                for pid, text in (("401", "first"), ("402", "second"), ("403", "private hidden"))
            ]})
            db.execute("INSERT INTO site_links(owner_id,kind,target,x_uid) VALUES (%s,'handle','shared','30')", (owner,))
            db.execute("INSERT INTO site_marks(owner_id,post_id,hidden) VALUES (%s,'403',true)", (owner,))
            for variant in db.execute("SELECT variant_id FROM media_variants"):
                media.publish_file(db, variant["variant_id"], picture)
            publication.assert_called_once()
            members = []
            with export_access.scope(db, owner):
                self.assertTrue(export_access.permitted(db, owner, "30"))
                export_reader(db, self.meta, "30", record_member=members.append, media_plan=self.refs)
            self.assertCountEqual(members, ["401", "402"])
            self.assertEqual(len(self.refs), 1)
            self.assertIsNone(next(iter(self.refs.values()))["provider_etag"])
            _, key, size = export_pack.assemble(uuid4(), self.meta, "30", self.refs, lambda: None)
            self.out.write_bytes(base64.b64decode(self.send("get", key=key)))
            self.assertEqual(size, self.out.stat().st_size)
            verify_reader(self.out)
            with zipfile.ZipFile(self.out) as z:
                self.assertIsNone(z.testzip())
                self.assertNotIn(b"private hidden", z.read("data.js"))
                self.assertNotIn(b"private hidden", z.read("events.jsonl"))
                self.assertIn("README.txt", z.namelist())
                self.assertEqual(json.loads(z.read("data/summary.json"))["events"], 2)
                names = [k for k in z.namelist() if k.startswith("objects/")]
                self.assertEqual(names, list(self.refs))
                self.assertEqual(z.read(names[0]), picture.read_bytes())
            self.s3.get_object.assert_not_called()
            self.assertEqual(self.channels.call_count, 1)
            self.requests.assert_not_called()

    def test_split_descriptor_then_header_legacy_video_and_many_small_files(self):
        # header + filename (106), payload, data descriptor (16).
        self.add(export_pack.PART - 109)
        self.add(export_pack.PART - 13 - 122 - 11)
        self.add(export_pack.PART + 177, legacy=True)
        for n in range(50):
            self.add(250 + n)
        self.roundtrip()

    def test_admin_probe_checks_real_worker_receipt_and_removes_only_its_inputs(self):
        from io import BytesIO

        from worker import export_check

        self.s3.get_object.side_effect = lambda Key, **kw: {
            "Body": BytesIO(base64.b64decode(self.send("get", key=Key)))
        }
        self.s3.list_objects_v2.side_effect = lambda Prefix, **kw: {
            "KeyCount": sum(x.startswith(Prefix) for x in self.send("list"))
        }
        self.s3.list_multipart_uploads.return_value = {}
        self.add(313)
        before = self.send("list")
        status = export_check.check()
        self.assertEqual(before, self.send("list"))
        self.assertEqual(status["files"], 6)
        self.assertEqual(status["calls"], 1)
        self.assertEqual(self.channels.call_count, 1)
        self.assertEqual(sum(i.args[0].calls for i in self.reserve.call_args_list), 1)
        self.reserve.side_effect = export_budget.PackError("export_month_reads")
        before_calls = self.s3.put_object.call_count
        with self.assertRaisesRegex(export_budget.PackError, "export_month_reads"):
            export_check.check()
        self.assertEqual(self.s3.put_object.call_count, before_calls)
        self.assertEqual(before, self.send("list"))

    def test_exact_part_no_temporary_object(self):
        self.add(export_pack.PART - 122)
        self.roundtrip()
        self.s3.put_object.assert_not_called()
        self.assertEqual(self.requests.call_count, 1)

    def test_metadata_only(self):
        self.roundtrip()
        self.requests.assert_not_called()

    def test_large_metadata_tail_with_small_media(self):
        self.add(39, legacy=True)
        self.roundtrip(extra=export_pack.PART + 100)
        self.assertEqual(self.channels.call_count, 1)
        self.requests.assert_not_called()

    def test_changed_source_and_failed_remote_call_stop_without_downloading(self):
        self.add(73)
        key = next(iter(self.refs.values()))["location_key"]
        self.send("put", key=key, bytes=encoded(b"z" * 73))
        self.metadata()
        with self.assertRaisesRegex(export_budget.PackError, "export_source"):
            export_pack.assemble(uuid4(), self.meta, "30", self.refs, lambda: None)
        self.s3.abort_multipart_upload.assert_called_once()
        self.assertEqual(self.send("list"), [])
        self.assertEqual(self.channels.call_count, 1)
        self.requests.assert_not_called()
        self.s3.get_object.assert_not_called()

    def test_failed_channel_stops_without_http_replay(self):
        self.add(80)
        self.metadata()
        self.channels.side_effect = lambda *args: None
        with self.assertRaisesRegex(export_budget.PackError, "export_worker"):
            export_pack.assemble(uuid4(), self.meta, "30", self.refs, lambda: None)
        self.requests.assert_not_called()
        self.channels.assert_called_once()
        self.s3.abort_multipart_upload.assert_called_once()

    def test_opt_in_http_counts_each_step(self):
        self.add(73)
        with patch.dict(os.environ, ARCHIVE_EXPORT_CHANNEL="0"):
            self.roundtrip()
        self.channels.assert_not_called()
        self.assertEqual(self.requests.call_count, 2)

    def test_quota_rejection_does_no_io(self):
        self.metadata()
        self.reserve.side_effect = export_budget.PackError("export_daily_calls")
        with self.assertRaisesRegex(export_budget.PackError, "export_daily_calls"):
            export_pack.assemble(uuid4(), self.meta, "30", self.refs, lambda: None)
        self.s3.create_multipart_upload.assert_not_called()
        self.requests.assert_not_called()

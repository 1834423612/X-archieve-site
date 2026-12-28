"""Exercise the queue, Python receipt checks and the real Worker together, fully offline."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from test_edge_media import CONFIG
from test_video import make_video
from worker import edge_media, jobs
from worker.database import connect
from worker.ingest import ingest_page

ROOT = Path(__file__).resolve().parents[1] / "cloudflare" / "ingest"


@unittest.skipUnless(shutil.which("node") and (ROOT / "node_modules/miniflare").is_dir(),
                     "Run npm ci in cloudflare/ingest for the workerd integration test")
class EdgeBridge(unittest.TestCase):
    def test_real_h264_round_trip(self):
        movie = make_video()
        sha = hashlib.sha256(movie).hexdigest()
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, **CONFIG, ARCHIVE_INTENT_DIR=tmp))
        db = self.enterContext(connect())
        self.addCleanup(db.rollback)
        wrapper = MagicMock(wraps=db)
        wrapper.rollback.side_effect = wrapper.commit.side_effect = lambda: None
        ingest_page(db, {"posts": [{"id": "910123", "author": {"id": "9101"},
                                    "media": [{"kind": "video", "url": "https://video.twimg.com/vid.mp4"}]}]})
        job = jobs.claim(db, lane="download")
        # The child needs only Node, a private temp folder and synthetic test data.
        with subprocess.Popen(["node", "test/bridge.mjs"], cwd=ROOT, text=True,
                              env={"PATH": os.environ["PATH"], "HOME": tmp, "TMPDIR": tmp},
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            def send(**data):
                print(json.dumps(data), file=proc.stdin, flush=True)
                return json.loads(proc.stdout.readline())

            def request(method, path, *, headers, body, **kwargs):
                result = send(path=path, init=dict(method=method, headers=headers, body=body.decode()))
                response = MagicMock(status=result["status"])
                response.read.return_value = result["body"].encode()
                return response

            send(movie=base64.b64encode(movie).decode(), bucket=CONFIG["R2_BUCKET"],
                 token=CONFIG["ARCHIVE_MEDIA_WORKER_TOKEN"])
            with patch("worker.edge_media.urllib3.HTTPSConnectionPool") as pool, \
                 patch("worker.media.bucket_client") as client, patch("worker.jobs.download") as local:
                pool.return_value.urlopen.side_effect = request
                client.return_value.head_object.side_effect = lambda **args: send(head=args["Key"])
                with edge_media.Client() as worker:
                    self.assertEqual(worker.probe(), 512 * 1024 * 1024)
                self.assertEqual(send(list=True), [])
                pool.return_value.urlopen.reset_mock()
                jobs.process(wrapper, job)
                local.assert_not_called()
                self.assertEqual(pool.return_value.urlopen.call_count, 2)
            row = db.execute("SELECT * FROM media_variants WHERE variant_id=%s", (job["media_variant_id"],)).fetchone()
            self.assertEqual((row["object_sha256"], row["video_codec"], row["width"], row["height"],
                              row["duration_seconds"], row["state"]), (sha, "h264", 32, 24, 2, "verified"))
            replica = db.execute("SELECT location_key FROM object_replicas WHERE object_sha256=%s", (sha,)).fetchone()
            self.assertEqual(send(list=True), [replica["location_key"]])
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)

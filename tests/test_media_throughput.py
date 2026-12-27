"""Isolated media queue regressions. No real CDN or object store requests."""

import hashlib
import io
import tempfile
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

from worker import jobs, media


class QueueConnections(TestCase):
    def test_download_lane_reuses_only_a_revalidated_public_origin(self):
        pool = MagicMock()
        response = pool.urlopen.return_value.__enter__.return_value
        response.status = 200
        response.stream.return_value = [b"image"]
        url = "https://pbs.twimg.com/media/one.jpg"
        addresses = ["8.8.8.8", "8.8.8.8", "8.8.4.4", "127.0.0.1"]

        def read(*_):
            for _ in range(3):
                with media.media_response(url) as (_, parts):
                    self.assertEqual(b"".join(parts), b"image")
            with self.assertRaises(ValueError), media.media_response(url):
                self.fail("Private address reached transport")

        with (
            patch("worker.jobs._run_queue", side_effect=read),
            patch("worker.media.socket.getaddrinfo", side_effect=[
                [(None, None, None, None, (ip, 443))] for ip in addresses
            ]) as dns,
            patch("worker.media.urllib3.HTTPSConnectionPool", return_value=pool) as create,
        ):
            jobs.run_queue("download", None)
        self.assertEqual(dns.call_count, 4)
        self.assertEqual([call.args[0] for call in create.call_args_list], addresses[1:3])
        self.assertEqual(pool.urlopen.call_count, 3)
        self.assertEqual(pool.close.call_count, 2)
        self.assertEqual(create.call_args.kwargs["assert_hostname"], "pbs.twimg.com")

    def test_r2_connections_are_lane_scoped_and_every_upload_is_read_back(self):
        client = MagicMock()
        data = b"verified bytes"
        client.get_object.side_effect = lambda **_: {"Body": io.BytesIO(data)}
        replica = {
            "backend": "r2", "storage_name": "test", "location_key": "entry",
            "object_sha256": hashlib.sha256(data).hexdigest(),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "image"
            path.write_bytes(data)

            def upload(*_):
                media.put(replica, path, "image/jpeg")
                media.put(replica, path, "image/jpeg")
                with self.assertRaisesRegex(ValueError, "checksum"):
                    media.put({**replica, "object_sha256": "0" * 64}, path, "image/jpeg")

            with (
                patch.dict("os.environ", {
                    "R2_ACCOUNT_ID": "a" * 32, "R2_ACCESS_KEY_ID": "fake", "R2_SECRET_ACCESS_KEY": "fake",
                }),
                patch("worker.jobs._run_queue", side_effect=upload),
                patch("worker.media.boto3.client", return_value=client) as create,
            ):
                jobs.run_queue("download", None)
                jobs.run_queue("download", None)
        self.assertEqual(client.upload_file.call_count, 6)
        self.assertEqual(client.get_object.call_count, 6)
        self.assertEqual(create.call_count, 2)
        self.assertEqual(client.close.call_count, 2)

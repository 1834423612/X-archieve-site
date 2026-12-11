import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from test_video import make_video

from worker.api import app
from worker.database import connect
from worker.ingest import ingest_page
from worker.jobs import claim, renew
from worker.media import publish_file


class PlaybackTest(unittest.TestCase):
    def test_partial_playback_and_unsatisfiable_range(self):
        data = make_video()
        with (
            connect() as db,
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                "os.environ",
                {
                    "ARCHIVE_STORAGE": "local",
                    "ARCHIVE_MEDIA_ROOT": tmp,
                    "ARCHIVE_INTENT_DIR": tmp + "/intents",
                },
            ),
        ):
            p = Path(tmp) / "clip.mp4"
            p.write_bytes(data)
            ingest_page(
                db,
                {
                    "posts": [
                        {
                            "id": "31415",
                            "author": {"id": "31"},
                            "media": [{"kind": "video", "url": "https://video.twimg.com/example.mp4"}],
                        }
                    ]
                },
            )
            j = claim(db)
            self.assertTrue(renew(db, j))
            self.assertFalse(renew(db, {**j, "lease_token": 0}))
            vid = j["media_variant_id"]
            publish_file(db, vid, p)
            meta = db.execute(
                "SELECT width,height,duration_seconds,video_codec FROM media_variants WHERE variant_id=%s",
                (vid,),
            ).fetchone()
            self.assertEqual(
                (meta["width"], meta["height"], float(meta["duration_seconds"]), meta["video_codec"]),
                (32, 24, 2, "h264"),
            )
            with patch("worker.api.connect", return_value=nullcontext(db)):
                c = app.test_client()
                url = f"/api/media/{vid}"
                resp = c.get(url, headers={"Range": "bytes=4-7"})
                self.assertEqual((resp.status_code, resp.data), (206, b"ftyp"))
                self.assertEqual(resp.headers["Content-Range"], f"bytes 4-7/{len(data)}")
                self.assertEqual(c.get(url, headers={"Range": "bytes=-3"}).data, data[-3:])
                self.assertEqual(c.get(url, headers={"Range": "bytes=999999-"}).status_code, 416)
                self.assertEqual(c.head(url).headers["Content-Length"], str(len(data)))
                self.assertEqual(c.head(url).data, b"")
            db.rollback()

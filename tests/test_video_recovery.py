"""No requests leave the test. Exercise the real MP4 probe and HLS assembler."""

import tempfile
from contextlib import contextmanager
from pathlib import Path
from unittest import TestCase
from unittest.mock import MagicMock, patch

from test_video import MASTER, VOD, make_video

from worker import jobs, media
from worker.database import connect
from worker.ingest import ingest_page

ROOT = "https://video.twimg.com/ext_tw_video/11001/pu/"
MP4 = ROOT + "input.mp4?tag=12"
HLS = ROOT + "master.m3u8?tag=12&v=abc1"
BROKEN = b"\0\0\0\x0cftypisom\0\0\x70\0mdat"


class VideoRecovery(TestCase):
    def setUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict("os.environ", {
            "ARCHIVE_STORAGE": "local", "ARCHIVE_MEDIA_ROOT": root + "/media",
            "ARCHIVE_INTENT_DIR": root + "/intents",
        }))
        self.enterContext(patch.object(jobs, "ROOT", Path(root)))
        db = self.enterContext(connect())
        self.addCleanup(db.rollback)
        self.db = MagicMock(wraps=db)
        self.db.rollback.side_effect = self.db.commit.side_effect = lambda: None
        self.formats = [{"container": "mp4", "url": MP4}, {"container": "m3u8", "url": HLS}]
        self.entry = {"type": "video", "url": MP4, "formats": self.formats}
        self.raw = {"id": "9821", "author": {"id": "9820"}, "media": {"all": [self.entry]}}
        self.files = {MP4: BROKEN, HLS: MASTER, ROOT + "video.m3u8": VOD}
        self.calls = []

    def enqueue(self, endpoint="fxembed-v2-profile"):
        post = {"id": "9821", "author": {"id": "9820"}, "_evidence": self.raw,
                "media": [{"kind": "video", "url": MP4}]}
        ingest_page(self.db, {"posts": [post]}, "fxembed", endpoint=endpoint)
        self.job = jobs.claim(self.db, lane="download")
        self.vid = self.job["media_variant_id"]

    @contextmanager
    def response(self, url, byte_range=None, **kwargs):
        if url == HLS:
            # The outer NamedTemporaryFile still owns this name. Losing it
            # could mask a CDN or playlist failure during context cleanup.
            spool = list((jobs.ROOT / ".state" / "spool").glob("*.part"))
            self.assertEqual(len(spool), 1)
            self.assertEqual(spool[0].stat().st_size, 0)
        self.calls.append(url)
        data = self.files[url]
        if isinstance(data, Exception):
            raise data
        yield url, [data]

    def process(self):
        with patch.object(media, "media_response", self.response):
            jobs.process(self.db, self.job)

    def test_corrupt_mp4_recovers_from_its_exact_rendition(self):
        self.files[ROOT + "clip.ts"] = make_video("mpegts")
        self.enqueue()
        self.process()
        self.assertEqual(self.calls, [MP4, HLS, ROOT + "video.m3u8", ROOT + "clip.ts"])
        variant = media.variant_info(self.db, self.vid)
        self.assertEqual(variant["state"], "verified")
        self.assertEqual(variant["source_url"], MP4)
        self.assertEqual(variant["video_codec"], "h264")
        self.assertEqual(self.db.execute(
            "SELECT state,payload->>'mediaRecovery' AS recovery FROM jobs WHERE job_id=%s",
            (self.job["job_id"],),
        ).fetchone(), {"state": "succeeded", "recovery": "video_truncated"})

    def test_reject_unrelated_or_ambiguous_sources(self):
        from worker.video_recovery import alternate_playlist

        self.enqueue()
        self.assertEqual(alternate_playlist(self.db, self.vid, MP4), HLS)
        for candidate in (
            HLS.replace("11001", "11002"), HLS.replace("ext_tw_video", "amplify_video"),
            HLS + "&token=SECRET", HLS.replace("/pu/", "/../"),
            HLS.replace("video.twimg.com", "pbs.twimg.com"), HLS.replace("/pu/", "/%2e%2e/"),
        ):
            self.db.execute(
                """UPDATE source_records SET body=jsonb_set(body,'{media,all,0,formats,1,url}',
                   to_jsonb(%s::text))""", (candidate,),
            )
            self.assertIsNone(alternate_playlist(self.db, self.vid, MP4))
        self.db.execute("""UPDATE source_records SET body=jsonb_set(body,'{media,all,0,formats}',
            (body#>'{media,all,0,formats}') || jsonb_build_array(jsonb_build_object(
               'container','m3u8','url',%s::text)))""", (HLS,))
        self.assertIsNone(alternate_playlist(self.db, self.vid, MP4))

    def test_protected_record_without_archive_authorization_cannot_retry(self):
        self.enqueue("fxembed-session")
        with self.assertRaises(ValueError):
            self.process()
        self.assertEqual(self.calls, [MP4])

    def test_missing_or_changed_ownership_stops_before_the_playlist(self):
        self.raw["author"]["id"] = "9828"
        self.enqueue()
        with self.assertRaises(ValueError) as err:
            self.process()
        self.assertEqual(self.calls, [MP4])
        jobs.handle_failure(self.db, self.job, err.exception)
        self.assertEqual(media.variant_info(self.db, self.vid)["last_error_code"], "video_truncated")

    def test_stale_lease_during_the_first_download_prevents_second_request(self):
        self.enqueue()
        self.db.execute("UPDATE jobs SET lease_token=lease_token+1 WHERE job_id=%s", (self.job["job_id"],))
        with self.assertRaises(jobs.LostLease):
            self.process()
        self.assertEqual(self.calls, [MP4])

    def test_second_attempt_cannot_publish_an_incomplete_playlist(self):
        self.enqueue()
        self.files[ROOT + "video.m3u8"] = VOD.replace(b"#EXT-X-ENDLIST", b"")
        with self.assertRaises(ValueError) as err:
            self.process()
        self.assertEqual(self.calls, [MP4, HLS, ROOT + "video.m3u8"])
        jobs.handle_failure(self.db, self.job, err.exception)
        row = media.variant_info(self.db, self.vid)
        self.assertEqual(row["last_error_code"], "video_hls_invalid")
        self.assertIsNone(row["object_sha256"])

    def test_cdns_retry_after_is_not_overridden_by_the_fallback(self):
        self.files[HLS] = media.UpstreamError(429, 320)
        self.enqueue()
        with self.assertRaises(media.UpstreamError) as err:
            self.process()
        jobs.handle_failure(self.db, self.job, err.exception)
        self.assertEqual(self.calls, [MP4, HLS])
        self.assertEqual(self.db.execute(
            """SELECT state,last_error_code,run_after>=now()+interval '320 seconds' AS honored
               FROM jobs WHERE job_id=%s""",
            (self.job["job_id"],),
        ).fetchone(), {"state": "paused", "last_error_code": "http_429", "honored": True})

    def test_unexpected_or_denied_content_does_not_fall_back(self):
        self.enqueue()
        for data in (b"<html>access denied</html>", media.UpstreamError(403),
                     media.UpstreamError(429, 120), media.UpstreamError(500)):
            self.calls.clear()
            self.files[MP4] = data
            with self.assertRaises((ValueError, media.UpstreamError)):
                self.process()
            self.assertEqual(self.calls, [MP4])

    def test_credentialed_or_encrypted_playlist_is_never_followed(self):
        self.enqueue()
        self.files[HLS] = MASTER.replace(
            b"#EXT-X-STREAM-INF", b'#EXT-X-SESSION-KEY:METHOD=AES-128,URI="secret"\n#EXT-X-STREAM-INF'
        )
        with self.assertRaises(ValueError) as err:
            self.process()
        self.assertEqual(self.calls, [MP4, HLS])
        jobs.handle_failure(self.db, self.job, err.exception)
        row = media.variant_info(self.db, self.vid)
        self.assertEqual(row["last_error_code"], "video_hls_protected")
        self.assertIsNone(row["object_sha256"])

    def test_alternate_redirect_stays_within_media_namespace(self):
        response = MagicMock(status=302, headers={"Location": HLS.replace("11001", "11002")})
        pool = MagicMock()
        pool.urlopen.return_value.__enter__.return_value = response
        with (
            patch("worker.media.socket.getaddrinfo", return_value=[(0, 0, 0, 0, ("8.8.8.8", 443))]),
            patch("worker.media.urllib3.HTTPSConnectionPool", return_value=pool),
            self.assertRaises(ValueError),
            media.media_response(HLS, expected_scope="ext_tw_video/11001"),
        ):
            self.fail("unsafe redirect")
        self.assertEqual(pool.urlopen.call_count, 1)

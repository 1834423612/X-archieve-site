import io
import tempfile
import unittest
from contextlib import contextmanager
from fractions import Fraction
from pathlib import Path
from unittest.mock import MagicMock, patch

import av

from worker import media
from worker.sources import attachments


def make_video(format_name="mp4", fragmented=False):
    data = io.BytesIO()
    options = {"movflags": "frag_keyframe+empty_moov+default_base_moof"} if fragmented else {}
    with av.open(data, "w", format=format_name, options=options) as mux:
        video = mux.add_stream("libx264", rate=5)
        video.width, video.height = 32, 24
        video.pix_fmt = "yuv420p"
        video.options = {"g": "5", "bf": "0", "sc_threshold": "0"}
        for i in range(10):
            frame = av.VideoFrame(32, 24, "yuv420p")
            for plane in frame.planes:
                plane.update(bytes([i * 9]) * plane.buffer_size)
            mux.mux(video.encode(frame))
        mux.mux(video.encode())
    return data.getvalue()


def make_audio():
    data = io.BytesIO()
    with av.open(
        data, "w", format="mp4", options={"movflags": "frag_keyframe+empty_moov+default_base_moof"}
    ) as mux:
        audio = mux.add_stream("aac", rate=48000)
        for start in range(0, 96000, 1024):
            frame = av.AudioFrame("fltp", "stereo", min(1024, 96000 - start))
            frame.sample_rate = 48000
            frame.time_base = Fraction(1, 48000)
            frame.pts = start
            for plane in frame.planes:
                plane.update(bytes(plane.buffer_size))
            mux.mux(audio.encode(frame))
        mux.mux(audio.encode())
    return data.getvalue()


def byte_range_playlist(data, name, durations):
    pos, boundaries = 0, []
    while pos < len(data):
        size = int.from_bytes(data[pos : pos + 4], "big")
        if data[pos + 4 : pos + 8] == b"moof":
            boundaries.append(pos)
        pos += size
    assert len(boundaries) == len(durations)
    text = f'#EXTM3U\n#EXT-X-TARGETDURATION:3\n#EXT-X-MAP:URI="{name}",BYTERANGE="{boundaries[0]}@0"\n'
    for i, (start, duration) in enumerate(zip(boundaries, durations, strict=True)):
        end = boundaries[i + 1] if i + 1 < len(boundaries) else len(data)
        text += f"#EXTINF:{duration},\n#EXT-X-BYTERANGE:{end - start}@{start}\n{name}\n"
    return (text + "#EXT-X-ENDLIST\n").encode()


BASE = "https://video.twimg.com/clip/"
VOD = b"#EXTM3U\n#EXT-X-TARGETDURATION:2\n#EXTINF:2,\nclip.ts\n#EXT-X-ENDLIST\n"
MASTER = b'#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=100000,CODECS="avc1.64000c"\nvideo.m3u8\n'


class VideoTest(unittest.TestCase):
    def test_reordered_duration_must_match_locally_and_the_complete_track(self):
        from types import SimpleNamespace

        from worker.video import _VideoTiming

        def verify(durations, count=5, total=25, reordered=True):
            timing = _VideoTiming()
            for i, duration in enumerate(durations):
                timing.observe(i if i < 2 else i + 20, duration, i == 2)
            timing.verify(SimpleNamespace(
                codec_context=SimpleNamespace(has_b_frames=reordered), frames=count, duration=total
            ))

        samples = [1, 1, 1, 21, 1]
        verify(samples)
        for wrong in ({"total": 31}, {"count": 6}, {"reordered": False}, {"count": 0}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                verify(samples, **wrong)
        for wrong in ([1, 1, 1, 20, 2], [1, 1, 0, 21, 2], [1] * 7 + [21]):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                verify(wrong, count=len(wrong), total=sum(wrong))

    def test_variable_frame_rate_b_frames_keep_the_original_mp4(self):
        # A long frame's MP4 sample duration follows decode order. Its
        # presentation timestamp can precede that sample by several frames.
        from worker.video import probe_video

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "hold.mp4"
            with av.open(str(path), "w", format="mp4") as mux:
                stream = mux.add_stream("libx264", rate=30)
                stream.width, stream.height = 32, 24
                stream.pix_fmt = "yuv420p"
                stream.options = {"g": "60", "bf": "1", "sc_threshold": "0", "b_strategy": "0"}
                for i in range(60):
                    frame = av.VideoFrame(32, 24, "yuv420p")
                    frame.pts = i + (20 if i >= 31 else 0)
                    frame.time_base = Fraction(1, 30)
                    for plane in frame.planes:
                        plane.update(bytes([i * 2]) * plane.buffer_size)
                    mux.mux(stream.encode(frame))
                mux.mux(stream.encode())
            width, height, duration, codec = probe_video(path)
            self.assertEqual((width, height, codec), (32, 24, "h264"))
            self.assertAlmostEqual(duration, 80 / 30, places=5)
            with self.assertRaises(ValueError):
                probe_video(path, expected=7)

    def test_rejects_empty_moov_and_metadata_only_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "empty.mp4"
            path.write_bytes(b"\0\0\0\x0cftypisom\0\0\0\x08moov\0\0\0\x08mdat")
            with self.assertRaises(ValueError):
                media.inspect_file(path, "video")
            path.write_bytes(make_video() + b"\0\0\1\0freecut")
            with self.assertRaises(ValueError):
                media.inspect_file(path, "video")

    def test_hls_only_variants_and_original_photos(self):
        hls = BASE + "master.m3u8"
        source = {"type": "video", "formats": [{"container": "m3u8", "url": hls}]}
        photo = {"type": "photo", "url": "https://pbs.twimg.com/media/abc?format=png&name=small"}
        self.assertEqual(
            [m["url"] for m in attachments({"media": {"all": [source, photo]}}, False)],
            [hls, "https://pbs.twimg.com/media/abc?format=png&name=orig"],
        )
        paid = {
            "type": "video",
            "video_info": {"variants": [{"content_type": "application/x-mpegURL", "url": hls}]},
        }
        self.assertEqual(attachments({"extendedEntities": {"media": [paid]}}, True)[0]["url"], hls)

    def download_sources(self, files, path):
        @contextmanager
        def response(url, byte_range=None):
            # Mock the public HTTPS transport only. Parse, remux and probe real bytes.
            media.validated_url(url)
            if url not in files:
                self.fail("Unexpected request " + url)
            data = files[url]
            if byte_range is not None:
                start, length = byte_range
                data = data[start : start + length]
            yield url, [data]

        with patch.object(media, "media_response", response):
            media.download(BASE + "master.m3u8", path)

    def test_finite_hls_becomes_standalone_mp4(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "video"
            self.download_sources(
                {
                    BASE + "master.m3u8": MASTER,
                    BASE + "video.m3u8": VOD,
                    BASE + "clip.ts": make_video("mpegts"),
                },
                dest,
            )
            with av.open(dest) as source:
                self.assertIn("mp4", source.format.name)
                self.assertEqual(len(list(source.decode(video=0))), 10)
            self.assertEqual(list(Path(tmp).iterdir()), [dest])

    def test_incomplete_unsafe_or_protected_playlist_does_not_publish(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "video"
            for invalid in (
                VOD.replace(b"#EXT-X-ENDLIST", b""),
                VOD.replace(b"clip.ts", b"https://example.org/clip.ts"),
                VOD.replace(b"#EXTINF", b'#EXT-X-KEY:METHOD=AES-128,URI="key"\n#EXTINF'),
                VOD.replace(b"#EXTINF:2", b"#EXTINF:9"),
            ):
                with self.subTest(playlist=invalid), self.assertRaises(ValueError):
                    self.download_sources(
                        {BASE + "master.m3u8": invalid, BASE + "clip.ts": make_video("mpegts")}, dest
                    )
                self.assertFalse(dest.exists())

    def test_separate_audio_and_fragmented_video_with_byte_ranges(self):
        video, audio = make_video(fragmented=True), make_audio()
        master = b'#EXTM3U\n#EXT-X-MEDIA:TYPE=AUDIO,GROUP-ID="aud",NAME="default",DEFAULT=YES,URI="audio.m3u8"\n#EXT-X-STREAM-INF:BANDWIDTH=10000,AUDIO="aud",CODECS="avc1.64000c,mp4a.40.2"\nvideo.m3u8\n'
        files = {
            BASE + "master.m3u8": master,
            BASE + "video.m3u8": byte_range_playlist(video, "video.mp4", [1, 1]),
            BASE + "audio.m3u8": byte_range_playlist(audio, "audio.mp4", [2]),
            BASE + "video.mp4": video,
            BASE + "audio.mp4": audio,
        }
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "clip"
            self.download_sources(files, dest)
            with av.open(dest) as result:
                self.assertEqual([s.type for s in result.streams], ["video", "audio"])
                self.assertEqual(len(list(result.decode(video=0))), 10)
            with av.open(dest) as result:
                self.assertGreater(sum(f.samples for f in result.decode(audio=0)), 95000)

    def test_spool_budget_and_range_truncation(self):
        video = make_video(fragmented=True)
        sources = {
            BASE + "master.m3u8": byte_range_playlist(video, "media.mp4", [1, 1]),
            BASE + "media.mp4": video,
        }
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "clip"
            with (
                patch.dict("os.environ", {"ARCHIVE_MAX_SPOOL_BYTES": str(len(video) + 4)}),
                self.assertRaises(ValueError),
            ):
                self.download_sources(sources, dest)
            self.assertEqual(list(Path(tmp).iterdir()), [])
            sources[BASE + "media.mp4"] = video[:-5]
            with self.assertRaises(ValueError):
                self.download_sources(sources, dest)

    def test_upstream_429_obeys_retry_after_without_following(self):
        response = MagicMock(status=429, headers={"Retry-After": "123"})
        pool = MagicMock()
        pool.urlopen.return_value.__enter__.return_value = response
        with (
            patch(
                "worker.media.socket.getaddrinfo",
                return_value=[(None, None, None, None, ("1.1.1.1", 443))],
            ),
            patch("worker.media.urllib3.HTTPSConnectionPool", return_value=pool),
            self.assertRaises(media.UpstreamError) as error,
            media.media_response(BASE + "one.ts"),
        ):
            self.fail("Rate-limited request yielded bytes")
        self.assertEqual((error.exception.status, error.exception.retry_after), (429, 123))
        self.assertEqual(pool.urlopen.call_count, 1)

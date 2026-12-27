import unittest

from worker.quality import best_video, original_photo, original_profile
from worker.sources import attachments


class SourceQualityTest(unittest.TestCase):
    def test_maximum_geometry_before_bitrate_with_unknown_hls_master(self):
        origin = "https://video.twimg.com/vid/"
        large = origin + "1920x1080/large.mp4"
        formats = [
            {"container": "m3u8", "url": origin + "stream.m3u8"},
            {"container": "mp4", "url": origin + "720x404/small.mp4", "bitrate": 5000000},
            {"container": "mp4", "url": large, "bitrate": "3200000"},
            {"container": "mp4", "url": origin + "1920x1080/low.mp4", "bitrate": "500000"},
            {"url": "https://other.invalid/vid/4096x2160/offsite.mp4"},
        ]
        row = {"media": {"all": [{"type": "video", "formats": formats}]}}
        self.assertEqual(attachments(row, False)[0]["url"], large)

    def test_explicit_larger_hls_and_highest_bitrate_for_unsized_files(self):
        origin = "https://video.twimg.com/vid/"
        formats = [
            {"url": origin + "master.m3u8", "resolution": "1920x1080"},
            {"url": origin + "lower.mp4", "width": 1280, "height": 720, "bit_rate": 3000000},
        ]
        self.assertEqual(best_video({"formats": formats}, False), formats[0]["url"])
        urls = [
            {"url": origin + "a.mp4", "bitrate": "900"},
            {"url": origin + "b.mp4", "bit_rate": 1000},
        ]
        self.assertEqual(best_video({"video_info": {"variants": urls}}, True), urls[1]["url"])

    def test_no_size_limits_on_original_images(self):
        host = "https://pbs.twimg.com"
        self.assertEqual(
            original_photo(host + "/media/abc.jpg:small?format=jpg&name=small&name=thumb"),
            host + "/media/abc.jpg?format=jpg&name=orig",
        )
        self.assertEqual(
            original_profile(host + "/profile_images/55/user_normal.png"),
            host + "/profile_images/55/user.png",
        )
        self.assertEqual(
            original_profile(host + "/profile_banners/55/66/1500x500"), host + "/profile_banners/55/66"
        )
        self.assertEqual(original_profile(host + "/media/x_normal.png"), host + "/media/x_normal.png")

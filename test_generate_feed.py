#!/usr/bin/env python3
"""Unit tests for fail-closed RSS generation. No network or cookie values."""
import io
import os
import sys
import tempfile
import types
import unittest
from unittest import mock

import generate_feed as gf


def _entries(n, shorts=()):
    out = []
    for i in range(n):
        vid = f"vid{i:03d}"
        title = "Short clip #shorts" if i in shorts else f"Episode {i}"
        duration = 30 if i in shorts else 600
        out.append({"id": vid, "title": title, "duration": duration, "upload_date": "20270101"})
    return out


class FakeYoutubeDL:
    listing = {"channel": "Test Channel", "entries": []}
    extract_error = None
    last_opts = None

    def __init__(self, opts):
        FakeYoutubeDL.last_opts = opts
        logger = opts.get("logger")
        if logger and FakeYoutubeDL.listing.get("_warn"):
            logger.warning(FakeYoutubeDL.listing["_warn"])

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def extract_info(self, url, download=False):
        if FakeYoutubeDL.extract_error:
            raise FakeYoutubeDL.extract_error
        info = dict(FakeYoutubeDL.listing)
        info.pop("_warn", None)
        return info


def _install_fake_ytdlp():
    fake = types.ModuleType("yt_dlp")
    fake.YoutubeDL = FakeYoutubeDL
    sys.modules["yt_dlp"] = fake


class SessionMessageTests(unittest.TestCase):
    def setUp(self):
        gf.reset_youtube_session_state()

    def test_detects_invalid_cookies(self):
        gf.note_youtube_message(
            "WARNING: [youtube] The provided YouTube account cookies are no longer valid. "
            "They have likely been rotated in the browser as a security measure."
        )
        self.assertEqual(gf.session_blocked_reason(), "YouTube account cookies are no longer valid")

    def test_detects_bot_check_with_unicode_apostrophe(self):
        gf.note_youtube_message("ERROR: [youtube] abc: Sign in to confirm you’re not a bot.")
        self.assertEqual(gf.session_blocked_reason(), "YouTube returned a bot-check")

    def test_detects_rate_limit(self):
        gf.note_youtube_message(
            "The current session has been rate-limited by YouTube for up to an hour."
        )
        self.assertEqual(gf.session_blocked_reason(), "YouTube rate-limited this session")

    def test_ordinary_download_error_is_not_blocking(self):
        gf.note_youtube_message("ERROR: [youtube] abc: Video unavailable")
        self.assertIsNone(gf.session_blocked_reason())


class CollectVideosTests(unittest.TestCase):
    def setUp(self):
        gf.reset_youtube_session_state()
        _install_fake_ytdlp()
        FakeYoutubeDL.extract_error = None
        FakeYoutubeDL.listing = {"channel": "Test Channel", "entries": _entries(12)}
        self.media_dir = tempfile.mkdtemp()

    def tearDown(self):
        gf.reset_youtube_session_state()

    def test_stops_after_num_videos_failed_candidates(self):
        attempts = []

        def fail_download(video_id, media_dir, feed_name, player_client=None):
            attempts.append(video_id)
            raise RuntimeError(f"Error downloading {video_id}: Video unavailable")

        with mock.patch.object(gf, "download_audio", side_effect=fail_download):
            with self.assertRaises(RuntimeError) as ctx:
                gf.collect_videos("feed", self.media_dir, "https://www.youtube.com/@chan", 5)
        self.assertIn("Could not download any videos", str(ctx.exception))
        self.assertEqual(attempts, ["vid000", "vid001", "vid002", "vid003", "vid004"])

    def test_aborts_immediately_on_bot_check(self):
        attempts = []

        def fail_download(video_id, media_dir, feed_name, player_client=None):
            attempts.append(video_id)
            raise RuntimeError(f"[youtube] {video_id}: Sign in to confirm you're not a bot.")

        with mock.patch.object(gf, "download_audio", side_effect=fail_download):
            with self.assertRaises(gf.SessionBlockedError):
                gf.collect_videos("feed", self.media_dir, "https://www.youtube.com/@chan", 5)
        self.assertEqual(attempts, ["vid000"])

    def test_aborts_when_listing_reports_invalid_cookies(self):
        FakeYoutubeDL.listing = {
            "channel": "Test Channel",
            "entries": _entries(8),
            "_warn": "The provided YouTube account cookies are no longer valid.",
        }
        attempts = []

        def fail_download(video_id, media_dir, feed_name, player_client=None):
            attempts.append(video_id)
            raise AssertionError("downloads should not start after invalid cookies")

        with mock.patch.object(gf, "download_audio", side_effect=fail_download):
            with self.assertRaises(gf.SessionBlockedError):
                gf.collect_videos("feed", self.media_dir, "https://www.youtube.com/@chan", 5)
        self.assertEqual(attempts, [])

    def test_successful_downloads_stop_at_num_videos(self):
        attempts = []

        def ok_download(video_id, media_dir, feed_name, player_client=None):
            attempts.append(video_id)
            info = {
                "title": video_id,
                "description": "",
                "upload_date": "20270101",
                "ext": "m4a",
            }
            return info, f"media/{feed_name}/{video_id}.m4a", "audio/mp4", 1234

        with mock.patch.object(gf, "download_audio", side_effect=ok_download):
            title, videos = gf.collect_videos(
                "feed", self.media_dir, "https://www.youtube.com/@chan", 3
            )
        self.assertEqual(title, "Test Channel")
        self.assertEqual([v["video_id"] for v in videos], ["vid000", "vid001", "vid002"])
        self.assertEqual(attempts, ["vid000", "vid001", "vid002"])

    def test_skips_unavailable_video_and_keeps_going(self):
        attempts = []

        def mixed_download(video_id, media_dir, feed_name, player_client=None):
            attempts.append(video_id)
            if video_id == "vid000":
                raise RuntimeError("Video unavailable")
            info = {
                "title": video_id,
                "description": "",
                "upload_date": "20270101",
                "ext": "m4a",
            }
            return info, f"media/{feed_name}/{video_id}.m4a", "audio/mp4", 1234

        with mock.patch.object(gf, "download_audio", side_effect=mixed_download):
            _, videos = gf.collect_videos(
                "feed", self.media_dir, "https://www.youtube.com/@chan", 2
            )
        self.assertEqual(attempts, ["vid000", "vid001"])
        self.assertEqual([v["video_id"] for v in videos], ["vid001"])


class MainFailClosedTests(unittest.TestCase):
    def setUp(self):
        gf.reset_youtube_session_state()
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.cwd = os.getcwd()
        os.chdir(self.tmpdir.name)
        self.addCleanup(lambda: os.chdir(self.cwd))

    def tearDown(self):
        gf.reset_youtube_session_state()

    def test_zero_item_feed_exits_nonzero_and_writes_nothing(self):
        config_path = os.path.join(self.tmpdir.name, "config.yml")
        with open(config_path, "w", encoding="utf-8") as f:
            f.write("feeds:\n  - name: demo\n    channel_url: https://www.youtube.com/@demo\n")

        argv = ["generate_feed.py", "-c", config_path]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            gf, "process_feed", return_value=([], [])
        ), mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            with self.assertRaises(SystemExit) as ctx:
                gf.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("0 downloaded items", err.getvalue())
        self.assertFalse(os.path.exists(os.path.join(self.tmpdir.name, "demo.xml")))

    def test_invalid_cookies_exit_nonzero_even_if_some_items_exist(self):
        videos = gf.generate_sample_videos("demo")
        config_path = os.path.join(self.tmpdir.name, "config.yml")
        with open(config_path, "w", encoding="utf-8") as f:
            f.write("feeds:\n  - name: demo\n    channel_url: https://www.youtube.com/@demo\n")

        def process_with_invalid_cookies(*args, **kwargs):
            gf.note_youtube_message("The provided YouTube account cookies are no longer valid.")
            return videos, ["Demo"]

        argv = ["generate_feed.py", "-c", config_path]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            gf, "process_feed", side_effect=process_with_invalid_cookies
        ), mock.patch("sys.stderr", new_callable=io.StringIO):
            with self.assertRaises(SystemExit) as ctx:
                gf.main()
        self.assertEqual(ctx.exception.code, 1)
        self.assertFalse(os.path.exists("demo.xml"))

    def test_successful_feed_still_writes_items(self):
        videos = gf.generate_sample_videos("demo")
        config_path = os.path.join(self.tmpdir.name, "config.yml")
        with open(config_path, "w", encoding="utf-8") as f:
            f.write("feeds:\n  - name: demo\n    channel_url: https://www.youtube.com/@demo\n")

        argv = ["generate_feed.py", "-c", config_path]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(
            gf, "process_feed", return_value=(videos, ["Demo"])
        ), mock.patch.object(gf, "pages_size_budget", return_value=0):
            gf.main()
        self.assertTrue(os.path.exists("demo.xml"))
        with open("demo.xml", encoding="utf-8") as f:
            xml = f.read()
        self.assertIn("<item>", xml)
        self.assertGreaterEqual(xml.count("<item>"), 1)

    def test_cli_test_mode_still_succeeds(self):
        argv = ["generate_feed.py", "--test", "-o", "test.xml"]
        with mock.patch.object(sys, "argv", argv):
            gf.main()
        self.assertTrue(os.path.exists("test.xml"))
        with open("test.xml", encoding="utf-8") as f:
            self.assertIn("<item>", f.read())


if __name__ == "__main__":
    unittest.main()

"""Explicitly opt in with one public Reel URL. No private export is read."""

import os
import tempfile
import unittest
from pathlib import Path

from akb.config import load_config
from akb.importers.instagram import normalize_url
from akb.media import check_tool, download


@unittest.skipUnless(os.environ.get("AKB_TEST_PUBLIC_REEL_URL"), "supply one public Reel URL")
class InstagramLiveIntegration(unittest.TestCase):
    def test_download_one_reel(self):
        config = load_config()
        source = normalize_url(os.environ["AKB_TEST_PUBLIC_REEL_URL"])
        self.assertEqual(source.kind, "reel")
        ffmpeg = check_tool(config.ffmpeg, ["-version"])
        yt_dlp = check_tool(config.yt_dlp, ["--ignore-config", "--no-plugin-dirs", "--version"])
        with tempfile.TemporaryDirectory() as temporary:
            video = download(yt_dlp, ffmpeg, source.canonical, Path(temporary))
            self.assertGreater(video.stat().st_size, 0)

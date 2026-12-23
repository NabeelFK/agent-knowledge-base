"""Opt-in generated-media tests. No network or private source data."""

import json
import os
import tempfile
import unittest
import wave
from pathlib import Path

from akb.config import Config
from akb.media import check_tool, extract_path, run
from akb.models import configured_model


@unittest.skipUnless(os.environ.get("AKB_TEST_FFMPEG") == "1", "set AKB_TEST_FFMPEG=1")
class FFmpegIntegration(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name).resolve() / "media's [with space],; 100%"
        self.directory.mkdir()
        self.ffmpeg = check_tool("ffmpeg", ["-version"])
        self.ffprobe = check_tool("ffprobe", ["-version"])

    def fixture(self, *, audio: bool, duration: str = "2.2") -> Path:
        options = ["-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"] if audio else []
        path = self.directory / "input.mp4"
        response = run(
            [
                self.ffmpeg,
                "-hide_banner",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=size=128x96:rate=25",
                *options,
                "-t",
                duration,
                "-c:v",
                "mpeg4",
                str(path),
            ]
        )
        self.assertEqual(response.returncode, 0, response.stderr)
        return path

    def test_frames_and_audio(self):
        input_path = self.fixture(audio=True)
        output = self.directory / "assets"
        output.mkdir()
        result = extract_path(
            self.ffmpeg, self.ffprobe, input_path, output, Config(self.directory), None
        )
        self.assertGreaterEqual(result["frames"], 2)
        report = json.loads((output / "frames.json").read_text(encoding="utf-8"))
        self.assertEqual([f["seconds"] for f in report["frames"]][:2], [0.0, 1.0])
        with wave.open(str(output / "audio.wav"), "rb") as audio:
            self.assertEqual((audio.getnchannels(), audio.getframerate()), (1, 16000))

    def test_missing_audio_and_short_video(self):
        input_path = self.fixture(audio=False, duration="0.2")
        output = self.directory / "assets"
        output.mkdir()
        result = extract_path(
            self.ffmpeg, self.ffprobe, input_path, output, Config(self.directory), None
        )
        self.assertEqual(result["transcription"], "no_audio")
        self.assertEqual(result["frames"], 1)

    def test_a_reserved_color_value_keeps_every_pixel(self):
        path = self.directory / "input.mp4"
        tags = ["-color_primaries", "bt709", "-colorspace", "bt709", "-movflags", "write_colr"]
        source = ["-f", "lavfi", "-i", "testsrc2=size=128x96:rate=10", "-t", "2.2"]
        made = run([self.ffmpeg, "-v", "error", *source, "-c:v", "mpeg4", *tags, str(path)])
        self.assertEqual(made.returncode, 0, made.stderr)
        valid = path.read_bytes()
        at = valid.index(b"nclx") + 4
        frames = []
        for number, data in enumerate((valid, valid[:at] + b"\0\0" + valid[at + 2 :])):
            path.write_bytes(data)
            output = self.directory / f"assets{number}"
            output.mkdir()
            result = extract_path(
                self.ffmpeg, self.ffprobe, path, output, Config(self.directory), None
            )
            self.assertEqual(path.read_bytes(), data)
            frames.append(
                [
                    run([self.ffmpeg, "-v", "error", "-i", str(p), "-f", "framemd5", "-"]).stdout
                    for p in sorted((output / "frames").iterdir())
                ]
            )
            if number == 0:
                self.assertNotIn("reserved_color_replaced", result)
        # FFmpeg before version 9 accepts the value, so only the pictures have to be the same.
        self.assertGreaterEqual(len(frames[0]), 2)
        self.assertEqual(*frames)

    @unittest.skipUnless(
        os.environ.get("AKB_TEST_MODEL"), "set AKB_TEST_MODEL to an existing small.en file"
    )
    def test_whisper_with_hostile_filter_path_characters(self):
        model, _ = configured_model(
            Config(self.directory, model=Path(os.environ["AKB_TEST_MODEL"]))
        )
        input_path = self.fixture(audio=True)
        output = self.directory / "assets"
        output.mkdir()
        result = extract_path(
            self.ffmpeg, self.ffprobe, input_path, output, Config(self.directory), model
        )
        self.assertEqual(result["transcription"], "complete")
        (output / "transcript.txt").read_bytes().decode("utf-8")

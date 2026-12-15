"""Optional tests for already-installed local inference components."""

import os
import tempfile
import unittest
from pathlib import Path

from akb.config import OCRConfig, OllamaConfig
from akb.intelligence.evidence import obj, string, validate
from akb.intelligence.ocr import Frame, recognize
from akb.intelligence.ollama import Ollama
from akb.media import check_tool, escape_filter_value, run


class LocalIntelligence(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("AKB_TEST_OLLAMA") == "1", "set AKB_TEST_OLLAMA=1")
    def test_ollama_structured_text(self):
        client = Ollama(OllamaConfig())
        schema = obj(excerpt=string(64))
        result = client.chat(
            "Copy the entire string in evidence verbatim into excerpt.",
            {"evidence": "Synthetic local inference"},
            schema,
        )
        validate(result, schema)
        self.assertEqual(result["excerpt"], "Synthetic local inference")

    @unittest.skipUnless(os.environ.get("AKB_TEST_OCR_PYTHON"), "set AKB_TEST_OCR_PYTHON")
    def test_paddleocr_generated_frame(self):
        with tempfile.TemporaryDirectory(prefix="akb-local-ocr-") as directory:
            root = Path(directory).resolve()
            frame = root / "synthetic.png"
            ffmpeg = check_tool("ffmpeg", ["-version"])
            font = os.environ.get("AKB_TEST_OCR_FONT")
            if not font and os.name == "nt":
                font = str(Path(os.environ["WINDIR"]) / "Fonts" / "arial.ttf")
            draw = "drawtext=text=TRANSITION 180:fontcolor=black:fontsize=56:x=60:y=60"
            if font:
                draw += ":fontfile=" + escape_filter_value(Path(font).resolve().as_posix())
            generated = run(
                [
                    ffmpeg,
                    "-hide_banner",
                    "-v",
                    "error",
                    "-f",
                    "lavfi",
                    "-i",
                    "color=c=white:s=780x200",
                    "-vf",
                    draw,
                    "-frames:v",
                    "1",
                    str(frame),
                ]
            )
            self.assertEqual(generated.returncode, 0, generated.stderr)
            original_cache = Path(
                os.environ.get("AKB_TEST_OCR_CACHE", str(Path.home() / ".paddlex"))
            )
            local_models = original_cache / "official_models"
            result = recognize(
                OCRConfig(
                    python=os.environ["AKB_TEST_OCR_PYTHON"],
                    device=os.environ.get("AKB_TEST_OCR_DEVICE", "cpu"),
                    cpu_fallback=False,
                    detection_dir=local_models / "PP-OCRv6_medium_det",
                    recognition_dir=local_models / "PP-OCRv6_medium_rec",
                    cache_dir=root / "cache",
                ),
                [Frame("frame-000000", 1.5, frame)],
            )
            output = result["frames"][0]
            self.assertEqual(output["seconds"], 1.5)
            self.assertTrue(
                any("180" in line["raw"] and line["polygon"] for line in output["lines"])
            )

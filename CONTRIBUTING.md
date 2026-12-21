# Contributing

From the checkout, run `.\scripts\setup.ps1 -Dev` in PowerShell or `sh scripts/setup.sh --dev` in a POSIX shell. Use Python 3.13 for local development. Activate the resulting environment before running these commands, or use its Python executable directly.

```sh
python -m ruff check .
python -m ruff format --check .
python -m unittest discover -s tests -v
akb doctor
```

The standard-library unit tests use synthetic JSON, temporary databases, and mocks for external commands and network. CI checks formatting, lint, and the unit suite on Ubuntu and Windows without media tools.

For a focused change, run the tests for the affected behavior. Use the full local suite for substantial implementation changes. For documentation changes, check links and verify changed commands against the CLI. See [engineering and validation instructions](AGENTS.md).

The generated-media integration suite is opt-in and works offline. It tests FFmpeg and FFprobe on a generated video. An optional path to a previously verified English Whisper model enables the transcription case.

```powershell
$env:AKB_TEST_FFMPEG = '1'
$env:AKB_TEST_MODEL = 'C:\path\to\ggml-small.en.bin'
.\.venv\Scripts\python.exe -m unittest discover -s tests/integration -v
```

```sh
AKB_TEST_FFMPEG=1 AKB_TEST_MODEL=/path/to/ggml-small.en.bin \
  .venv/bin/python -m unittest discover -s tests/integration -v
```

The separate live integration test runs only when `AKB_TEST_PUBLIC_REEL_URL` contains one public Reel you have permission to retrieve. It downloads into a temporary directory. To smoke-test the full CLI with live media, use a disposable workspace and an export containing that single Reel. Review the dry run before invoking `process --limit 1`.

Local inference integration tests also use explicit environment flags. Set `AKB_TEST_OLLAMA=1` for the default local model. To test OCR on a generated frame, set `AKB_TEST_OCR_PYTHON` to an existing interpreter and, optionally, set `AKB_TEST_OCR_CACHE`, `AKB_TEST_OCR_DEVICE`, or `AKB_TEST_OCR_FONT`. The OCR case requires FFmpeg with drawtext and installed PaddleOCR models. The tests run with `python -m unittest discover -s tests/integration -v`.

## Reporting and contributing

Use [Discussions](https://github.com/NabeelFK/agent-knowledge-base/discussions) for questions and [Issues](https://github.com/NabeelFK/agent-knowledge-base/issues) for reproducible bugs and feature requests. Follow [SECURITY.md](SECURITY.md) for vulnerabilities. Use synthetic examples and omit personal data.

Keep pull requests focused. Describe the behavior, platform and tests you ran. Contributions are provided under the project's [MIT License](LICENSE). Retain third-party notices.

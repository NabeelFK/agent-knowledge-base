# Contributing

Use `scripts/setup.ps1 -Dev` or `sh scripts/setup.sh --dev` to provision the local developer environment. Run the checks from that environment.

```sh
python -m ruff check .
python -m ruff format .
python -m unittest discover -s tests -v
akb doctor
```

The standard-library unit tests use synthetic JSON, temporary databases, and mocks for external commands and network. CI checks formatting, lint, and the unit suite on Ubuntu and Windows without media tools.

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

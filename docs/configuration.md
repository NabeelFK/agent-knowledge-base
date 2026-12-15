# Configuration and troubleshooting

AKB reads `config.toml` in the current directory if present. Pass `akb --config <file> <command>` to use another UTF-8 TOML file. Paths from that file are relative to its directory. The default workspace is `.akb` relative to the config directory or current directory when the config is absent. The vault path is optional. The default Whisper path is `<workspace>/models/ggml-small.en.bin`.

Environment variables `AKB_WORKSPACE`, `AKB_VAULT`, and `AKB_MODEL` override file settings. Relative environment paths are based on the current directory. Global `--workspace` overrides the workspace environment value and `init --vault` overrides the configured vault. AKB does not auto-load `.env` files. Windows paths in TOML can use forward slashes or single-quoted literal strings. Start from [config.example.toml](../config.example.toml).

- `[media].frame_rate` accepts 0.01 to 10 frames per second. The default is 1 and frames retain the decoded video dimensions.
- `[media].pace_seconds` accepts 2 to 300 seconds between downloader operations. The default is 3.
- `[tools]` selects trusted executables by name or path. Name lookup uses absolute PATH directories. Use an absolute executable path if a Windows package alias cannot launch. AKB uses native executable files on Windows.
- `[whisper].language` defaults to `en`. Use a verified multilingual GGML model and set `multilingual = true` to enable `language = "auto"` or a supported language code. AKB checks language mode against known English-only weights and relies on local configuration to identify custom multilingual weights.
- `[whisper].gpu` defaults to false. Set it to true only with a compatible whisper.cpp/FFmpeg build and hardware.
- `[whisper].sha256` supplies an independently obtained SHA-256 for a custom model. The built-in pinned hash applies to `ggml-small.en.bin` by default. Use `akb model verify` for an offline check.

## Whisper model provenance

The optional download uses `ggml-small.en.bin` at revision `c521a4b02f422512d734391fdf08bb08c0862f68` and SHA-256 `c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d`. The pinned file page publishes the expected digest independently of the local file. The downloader needs a destination filesystem with hard link support for atomic publication. A verified existing file is reused. [Pinned whisper.cpp model and checksum](https://huggingface.co/ggerganov/whisper.cpp/blob/c521a4b02f422512d734391fdf08bb08c0862f68/ggml-small.en.bin)

## Troubleshooting

- `akb doctor` reports optional tools and model availability. `--require-media` and `--require-whisper` make missing selected capabilities return a failure code. Check the installed filter with `ffmpeg -hide_banner -h filter=whisper`. Use `process --no-transcript` for basic media extraction with a build without Whisper. [FFmpeg filter documentation](https://ffmpeg.org/ffmpeg-filters.html)
- Run `yt-dlp --ignore-config --no-plugin-dirs --version` to check executable access. Managed shells may restrict a working host installation. Configure `[tools].yt_dlp` if the installed executable is outside PATH. Public posts can become private, region-restricted, or unavailable. Review the failure in `akb status` and wait out any cooldown. [yt-dlp CLI reference](https://github.com/yt-dlp/yt-dlp#usage-and-options)
- With PowerShell 5.1, read transcripts using `Get-Content -LiteralPath '.\transcript.txt' -Encoding UTF8`. Speech-recognition errors belong to the raw transcript. Caption normalization applies only to imported metadata.
- Low disk space or insufficient permissions can prevent publication. Confirm free space and that the workspace is writable, then inspect the recorded failure. Run `akb clean` to remove interrupted staging directories.

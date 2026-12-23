# Configuration and troubleshooting

AKB reads `config.toml` in the current directory if present. Pass `akb --config <file> <command>` to select an independent workspace configuration. With no file, AKB uses its built-in defaults. A command to edit configuration can create the selected file in an existing directory. Start from [config.example.toml](../config.example.toml) for direct editing.

## Inspect, validate and edit

```text
akb config show --json
akb config get ollama.model
akb config describe media.frame_rate
akb config validate --json
akb config set media.frame_rate 0.5 --dry-run --json
akb config set media.frame_rate 0.5
akb config reset media.frame_rate
```

Use dotted keys such as `paths.vault` or `retention.video`. The schema lists each key's type, description, default, constraints, applicable override, and whether it affects processing, filesystem access, a service or future relevance decisions. `config describe` reads the schema independently of the TOML file. `config show` includes derived locations and model selections, such as the database at `<workspace>/state.sqlite3`, the default Whisper weights at `<workspace>/models/ggml-small.en.bin`, and the Ollama vision model fallback.

Use `true` or `false` for booleans and literal values for strings, paths and enumerated settings. Lists passed to `config set` use a JSON array of strings. On Windows PowerShell 5.1, the `config topics` commands avoid passing embedded JSON quotes. To unset a value, use `config reset <key>`. Reset removes the assignment so the built-in default applies unless a higher layer supplies a value.

### Precedence

| Priority | Layer | Resolution |
| --- | --- | --- |
| 1 | Built-in defaults | The default workspace is `.akb` relative to the selected configuration file. The vault is optional. |
| 2 | UTF-8 TOML | Relative paths start at the resolved file's directory. Windows paths can use forward slashes or single-quoted literal strings. |
| 3 | Environment | Nonempty `AKB_WORKSPACE`, `AKB_VAULT`, and `AKB_MODEL` override `paths.workspace`, `paths.vault`, and `whisper.model`. Relative values start at the current directory. AKB does not load `.env` files. |
| 4 | Runtime options | Global `--workspace`, `init --vault` and `extract --ocr-device` apply to one invocation. Relative CLI paths start at the current directory. |

`config show` and `config get` report `configured` as the literal TOML value, or `null` when absent. `effective` is the resolved value from the layer named by `origin`. Use `akb --workspace <path> config show` to inspect a workspace runtime override. File edits never persist environment or runtime values. If a runtime layer masks the saved change, the preview identifies it.

Changing `paths.workspace` selects the database and artifacts at that location for later commands. Changing `paths.vault` selects the destination for later note writes. A configuration edit itself leaves existing files in place.

### Knowledge interests

```text
akb config topics list
akb config topics add "SEO" "Blender"
akb config topics remove "Photography" --dry-run
akb config topics remove "Photography"
akb config topics replace "Education" "Photography" "Copywriting"
akb config topics reset
```

Knowledge interests (`intelligence.scope`) and categories (`intelligence.categories`) each accept 1 to 50 entries, with up to 100 characters per entry. Short labels leave more room for source evidence in the model's context window. AKB trims surrounding whitespace, matches duplicates and removals case-insensitively, and keeps the first spelling and original order. Removing the last topic is invalid. Reset restores the built-in topics. A scope change affects future classification and explicit reprocessing. It leaves existing knowledge, original sources, evidence, acquired resources and manual relevance decisions in place.

Set `intelligence.categories` to the category labels for newly extracted knowledge. For example, use `categories = ["Field notes", "Methods", "References"]` under `[intelligence]` in the TOML file. Categories organize records. The scope controls relevance. Use `search.scope` to choose whether searches respect current relevance or include every completed record. [Search guide](search.md#search)

Use `akb reassess plan --stale-scope` to review previously assessed imports whose automated decisions used an earlier or unknown scope. An explicit, bounded `akb reassess run` applies the current interests. A paused run requires the same ordered scope and classifier settings when resumed. [Reassess imported sources](knowledge.md#reassess-imported-sources)

### Validation and previews

`config validate` checks known fields, ranges, paths, loopback HTTP endpoints, list items and related settings such as Ollama's output limit and context. Unknown fields produce a warning and are preserved. A valid configuration can also report unavailable optional executables, absent weights, additional setup or unusual settings. The command uses local filesystem checks. Use `akb doctor` for capability probes and `akb doctor --intelligence` for an explicit Ollama and OCR check. These probes are separate from configuration validation.

Use `--dry-run` with `set`, `reset` or a topic edit to review the old and new persistent and effective values, overrides, setting impact and warnings. Dry runs leave the configuration file, vault and processing workspace untouched. Configuration commands perform no downloads, inference, source processing or database operations. JSON uses the same versioned output convention as retrieval. Exit status 0 indicates success, 2 indicates invalid input, invalid configuration or a stale preview, and 1 indicates a file or operation failure.

### File compatibility and safety

Local agent policy is administered separately with `akb permissions`. `[agents].consultation_policy` (`"explicit"` default, `"context_aware"`, or `"always"`) controls when connected agents are encouraged to search existing knowledge without granting additional permissions; it is marked sensitive so MCP clients cannot modify it. After changing it via `akb config set`, run `akb agents sync --yes` (or save through AKB Setup) and restart active agent sessions so updated skills and MCP instructions take effect. Agent and MCP configuration edits reuse the prepared-change service and check every change against setting metadata. Workspace and vault paths, executables, endpoints, integrity checks, and retention changes require the direct local configuration workflow. [Agent policy and configuration access](permissions.md#configuration-and-filesystem) | [Local MCP server](mcp.md)

Writes target a regular local file in an existing directory. AKB refuses links, junctions, read-only files and unsafe Windows device or share paths. The writer validates the proposed TOML and verifies that only the requested values changed. It preserves unrelated comments, formatting, sections and unknown values. For a complex layout such as an inline table, edit the file directly if AKB declines the targeted edit. Use direct editing to repair malformed TOML or invalid existing settings. Reads accept files up to 1 MiB and targeted edits accept files up to 256 KiB.

An actual write uses a directory-local lock, checks the file again and publishes a flushed same-directory staging file. An existing file is atomically replaced. Saving an identical assignment leaves the file untouched. A concurrent edit detected after preview requires a fresh preview. If an interrupted process leaves a `.akb-config-*.tmp` file, the complete configuration is still the selected TOML file. Remove the staging file only after confirming no configuration writer is active.

## Workspace and tools

Windows Setup can reuse [existing processing tools and models](installation.md#reusing-an-existing-setup). Reopen **Media tools** or run `akb setup --only models` to check local resources. For optional semantic indexing, reopen **Search preferences** or use `akb setup --only relevance`. These settings are independent of the provider used to write notes.

- `[media].frame_rate` accepts 0.01 to 10 frames per second. The default is 1 and frames retain the decoded video dimensions.
- `[media].pace_seconds` accepts 2 to 300 seconds between downloader operations. The default is 3.
- `[media].automatic_download` is your standing permission for `akb queue watch` to download supported Instagram and TikTok videos, including videos whose caption is missing or too vague to show their relevance, and to resolve TikTok short links. The default is false. A session's `--allow-download` or `--no-download` overrides it. It never permits an external AI provider, and agents cannot change it. [Captured videos](capture.md#videos-from-instagram-and-tiktok)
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
- With PowerShell 5.1, avoid writing `config.toml` using `Set-Content -Encoding UTF8` or `Out-File -Encoding UTF8`: PowerShell 5.1 prepends a UTF-8 BOM that strict TOML parsers reject (`Configuration must contain valid UTF-8 TOML.`). Prefer `akb setup` or `akb config set`, or write BOM-free UTF-8 with `[System.IO.File]::WriteAllText($path, $text, [System.Text.UTF8Encoding]::new($false))`.
- Low disk space or insufficient permissions can prevent publication. Confirm free space and that the workspace is writable, then inspect the recorded failure. Run `akb clean` to remove interrupted staging directories.

## Local intelligence

- `[ollama]` selects the loopback HTTP endpoint, local model, optional separate vision model, context, output-token limit, temperature, timeout, retry count, keep-alive duration, and thinking mode. Configure models with structured output support. Set `[intelligence].vision = false` to use a text-only model throughout.
- `[ocr]` is optional and disabled by default. Set `python` to an existing interpreter, `device` to `cpu` or `gpu:0`, and supply installed model directories or a PaddleX cache. `--ocr-device` overrides the device for one run. CPU fallback and the CPU setting `enable_mkldnn = false` are defaults. `max_frames`, `max_side`, and `timeout` control workload.
- `[intelligence].scope` defines the topics accepted for knowledge extraction. The defaults cover AI engineering, software development, developer tools, digital design disciplines, game development and technical 3D work. Replace the list to follow other subjects. No topic is excluded in code. An uncertain relevance decision keeps the item available for review without scheduling a download.
- `[intelligence].vision_frames` limits distinct frames inspected by Ollama. OCR novelty, technical terms, and temporal separation prioritize likely demonstrations. `evidence_chars` bounds evidence across synthesis requests and `chunk_chars` bounds evidence per request. A longer text is divided between requests, at line ends where possible. The model context and output budget can reduce both limits. The raw evidence and candidate artifacts retain the omitted material.
- `akb extract --source-id <id>` targets one import. `--reprocess` runs a finished source again and `--fresh` repeats its model requests. `--no-download` uses existing evidence and cached media. `--retry-errors` includes failed records in batch selection. `--write-note` requires a configured vault and a filesystem that supports hard links for atomic publication. It creates missing notes and updates the generated part of existing ones.
- `[providers]` configures the provider-independent intelligence router (supporting `fully_local`, `hybrid`, and `fully_external` modes): `default` (default `"ollama"`), per-operation provider overrides (`relevance`, `vision`, `synthesis`, `reassessment`), per-operation model overrides (`relevance_model`, `vision_model`, `synthesis_model`, `reassessment_model`), external fail-closed flags (`allow_external`, `allow_external_images`, `allow_external_reassessment`, `allowed_external`), optional bounded unattended background external processing (`allow_unattended_external` default `false`, `unattended_max_requests_per_day` default `50` [1–5000, one daily allowance for manual and background requests alike, bounds dispatch count only and is not a guaranteed monetary spending limit], `unattended_max_failures_per_hour` default `3` [1–50]), experimental CLI safeguards (`allow_experimental`, `allowed_experimental`, `acknowledged_experimental`, `allow_experimental_text`, `allow_experimental_images`, `allow_experimental_reassessment`, `allow_experimental_fallback`, `allow_experimental_bulk`, `allow_experimental_unattended`), fallback policy (`none`, `local_only`, `explicit_external`), per-provider model defaults, `timeout`, and `retries`. All 34 `providers.*` settings are marked sensitive (redacted on agent read and denied on agent write). [Intelligence providers](providers.md)

## Frames and storage

- `[inbox]` configures durable inbox, queue, and scheduling defaults: `default_priority` (`50`, `0–100`), `max_submission_bytes` (`10 MiB`, sensitive), `default_max_attempts` (`3`, `1–10`, sensitive), `default_list_limit` (`50`, `1–500`), `lease_seconds` (`300`, sensitive), `default_run_limit` (`3`, `1–20`), `lease_renew_seconds` (`60`, `5–600`, sensitive), `retry_backoff_seconds` (`60`, sensitive), `max_retry_backoff_seconds` (`1800`, sensitive), `unknown_reset_defer_seconds` (`900`, sensitive), and `max_schedule_inspect` (`50`, `1–200`). [Inbox and processing queue](inbox.md)
- `[search]` sets `results` (`10`, `1–100`), the default page size of `akb search` and `akb related`, and the optional [search by meaning](search.md#search-by-meaning): `semantic` (`false`), `embedding_model`, `dimensions` (`256`, `0` keeps all), `gpu` (`false`), `keep_alive` (`"1m"`), `timeout` (`20` seconds per search), `candidates` (`50`, `1–200`), `min_similarity` (`0.4`, `0–1`) and `passages` (`24` per entry, `1–100`). Run `akb index embed` after changing the model or `dimensions`, and `akb index rebuild` after changing `passages`.
- `[visuals].max_per_source` limits the frames kept for notes. It accepts 0 to 24 and defaults to 6.
- `[retention]` sets a period for `video`, `audio`, `frames`, `checkpoints`, `visuals`, `evidence` and `knowledge`. Use `"keep"` or a number of days such as `"30d"`. `video` also accepts `"discard"`, which is its default. The periods apply only when you run `akb clean --policy`. [What each category affects](knowledge.md#free-disk-space)

## Continuous queue settings

Set these optional values under `[watch]` for `akb queue watch`.

| Key | Default | Effect |
| --- | ---: | --- |
| `poll_seconds` | 2 | Initial idle wait. The range is 1–60 seconds. |
| `idle_poll_seconds` | 15 | Maximum idle wait. It must be at least `poll_seconds` and at most 60 seconds. |
| `resource_seconds` | 10 | Availability sample cache duration and resource recheck interval, 1–300 seconds. |
| `min_memory_mib` | 0 | Available physical memory required for inference or media work. |
| `min_disk_mib` | 256 | Minimum free space per applicable volume in MiB. |
| `min_gpu_mib` | 0 | Minimum sampled free NVIDIA VRAM for explicitly configured GPU OCR or Whisper. |
| `window` | empty | Daily local-time window in `HH:MM-HH:MM` form, including overnight ranges. |

Zero disables the corresponding resource threshold. With a threshold enabled, an unavailable measurement defers the applicable work. AKB reads available physical memory through Windows system APIs and Linux procfs, and uses standard filesystem free-space measurements. NVIDIA measurements use the smallest reported free value across visible adapters when `nvidia-smi` is installed. These measurements can be stale or change while work runs, and do not predict model fit or enforce memory, VRAM or CPU limits. CPU-only systems need no NVIDIA tool. macOS memory and GPU measurements are currently unavailable through this policy.

These thresholds apply to the monitor. The manual queue command retains its existing configuration. A monitor session reloads valid settings between jobs. Workspace and vault changes require restart. See [foreground monitoring](inbox.md#foreground-continuous-monitoring).

## Capture folder

`[capture].directory` is a folder on your computer that receives [capture files](capture.md) from your scripts and other programs. Folder capture is off while it is unset. The folder must exist and lie outside the workspace. A running monitor picks up a new value. Agents cannot read or change it.

## Telegram

`telegram.enabled` turns Telegram capture on. It is false by default and owner-only; while it is off, AKB reads no bot token and makes no Telegram request. `telegram.user_id` is the authorized numeric Telegram user ID, quoted as a string. It is empty by default and is owner-only. The bot token belongs in the OS credential store. See [Telegram capture](telegram.md) for the commands and delivery limits.

## Retired Discord settings

Discord capture was never released and has been removed. An existing `[discord]` table (`channel_id`, `sender_ids`, `credential_source`) is ignored and preserved, and configuration commands report it once as unsupported fields. You can delete it. `config set` no longer accepts `discord.*` keys. See [Retired: Discord](capture.md#retired-discord) for the legacy maintenance commands.

## Credential stores

Telegram's bot token and encryption key are separate entries in the store of the operating system. There is no fallback to a file, environment variable or configuration setting.

| Store | Tested with |
| --- | --- |
| Windows Credential Manager | The real store, locally and on a Windows CI runner |
| macOS Keychain | Simulated system libraries and the real Keychain on a macOS CI runner |
| Linux Secret Service | A stand-in for `secret-tool` only |

The macOS Keychain grants access to the Python program that stored an entry, so other scripts of the same Python can read it without a question. Windows and Linux do not separate programs of one account either. AKB still removes `AKB_DISCORD_TOKEN`, used by the retired Discord capture, from the environment of the programs it starts.

## Login service and system tray

- `[service]` configures optional user-login execution (`akb service install`): `write_note` (`false`, sensitive), `log_max_bytes` (`1048576`, 64 KiB–10 MiB, sensitive), and `log_backups` (`3`, 1–10, sensitive). Agents cannot view or modify `[service]` settings.
- `[tray]` configures the tray and menu bar (`akb tray` or `akb-tray`). Notifications default to `false`. `poll_seconds` defaults to 5 and accepts values from 1 to 60. [Login startup and tray](service-and-tray.md)

## Updates

`updates.automatic` (`true`) lets the tray and AKB Setup ask GitHub for the newest stable release when they start and then every `updates.interval_hours` (24, from 1 to 720). The monitor, the MCP server and ordinary commands never check. A check sends no version, identifier or workspace detail, and it downloads nothing. [Update AKB](installation.md#update-akb)

## Search

Search defaults to `[search].scope = "effective"` (or `"completed"` to include all completed records regardless of effective relevance), with per-query `--limit` and `--scope` overrides. The index is part of the workspace database. [Search and retrieval](search.md)

See [Installation guide](installation.md), [Setup wizard](setup-wizard.md), and [Local intelligence setup](intelligence.md) for guided setup, hardware profiles, and compatibility details.

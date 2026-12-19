# Intelligence Providers

AKB uses a provider-independent intelligence architecture that keeps **local Ollama** as the default and requires zero cloud accounts, zero API keys, zero paid subscriptions, and zero additional core runtime dependencies.

## Three intelligence modes

AKB derives the effective intelligence mode directly from your `[providers]` operation routing (`relevance`, `vision`, `synthesis`, `reassessment`) and `fallback` policy—there is no separate conflicting mode flag:

1. **`fully_local` (default)**: All active intelligence operations use local `ollama`. Requires zero external accounts or API keys.
2. **`hybrid`**: Combines local `ollama` and explicitly authorized external providers per operation (or uses external operations with `fallback = "local_only"`).
3. **`fully_external`**: All active intelligence operations use compatible, explicitly authorized external providers with `fallback = "none"` or `"explicit_external"`. **No Ollama or local general-purpose LLM is required** (`akb doctor --intelligence` and `akb extract` never initialize or contact Ollama when unused). Source storage, media processing (FFmpeg/Whisper/PaddleOCR), evidence grounding, SQLite state, FTS5 search, collections, and permissions always remain local.

Switching between modes never deletes existing knowledge, collections, resources, relevance decisions, or historical provider provenance, and never triggers silent reprocessing.

## Final v0.1.0 provider lineup (7 providers)

| Provider ID | Support Tier | Execution Assurance | Locality | Text | Vision | Structured JSON | Supported Modes | Verification Status |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `ollama` | `standard_local` | `local_loopback` | `local` | Yes | Yes (model-dependent) | Native (`format`) | `supervised`, `unattended` | Live-verified locally (`qwen3.5:4b`) |
| `claude-cli` | `standard_external` | `tool_disabled_restricted` | `external` | Yes | Yes (`--input-format stream-json --output-format stream-json --verbose` base64 stdin, `--tools ""`) | Native (`--json-schema`) | `supervised`, `unattended` | Text inference live-verified. Vision transport returned successfully during one live request. The structured-output audit rejected its response. Transport, parsing and the audit correction passed deterministic tests. Live visual interpretation is deferred to Phase 13. |
| `codex-cli` | `experimental_cli` | `experimental_residual_tools` | `external` | Yes | Yes (`-i <tmp_img>`, all 11 `--disable` flags preserved) | Native (`--output-schema`) | `supervised` only | Individual text (2 turns) and vision (1 turn) live-verified (`codex-cli 0.177.4`, ChatGPT subscription, `0` unexpected tool events) |
| `antigravity-cli` | `experimental_cli` | `experimental_residual_tools` | `external` | Yes | **No** (no official CLI image flag / undocumented stream-json image schema) | Native (`--json-schema`) | `supervised` only | Individual text inference live-verified (`agy 1.5.31`, 2 Stage 3 turns; 24 KiB `-p` cap) |
| `openai-api` | `optional_api` | `stateless_api` | `external` | Yes | Yes (model-dependent) | Native (`json_schema`) | `supervised`, `unattended` | Deterministically verified (mocked HTTP only) |
| `anthropic-api` | `optional_api` | `stateless_api` | `external` | Yes | Yes (model-dependent) | Native (`output_config`) | `supervised`, `unattended` | Deterministically verified (mocked HTTP only) |
| `gemini-api` | `optional_api` | `stateless_api` | `external` | Yes | Yes (model-dependent) | Native (`responseSchema`) | `supervised`, `unattended` | Deterministically verified (mocked HTTP only) |

> **Retired standalone `gemini-cli` intelligence provider**: Standalone `gemini-cli` was retired from AKB's v0.1.0 intelligence provider lineup after Google's individual Gemini Code Assist OAuth returned `"This client is no longer supported for Gemini Code Assist for individuals. To continue using Gemini, please migrate to the Antigravity suite of products."` Enterprise/Vertex AI/API-key usage of Gemini CLI upstream is separate, and Gemini models remain supported in AKB through **`antigravity-cli`** and **`gemini-api`**. Obsolete configurations referencing `gemini-cli` fail closed with an actionable `retired_provider` diagnostic rather than silently switching providers. Existing historical provenance records are preserved untouched.

> **Agent integration vs. intelligence provider**: Connecting Claude Code, Codex, Gemini CLI (enterprise/API-key users), or Antigravity as an external MCP/skill consumer (`akb agents`) is separate from using a provider as an AKB extraction/synthesis engine.

## Independent per-operation model selection & discovery

Each of the four intelligence operations supports an independent provider and model override (all marked `sensitive = true`):

- Providers: `providers.default`, `providers.relevance`, `providers.vision`, `providers.synthesis`, `providers.reassessment`
- Per-operation model overrides: `providers.relevance_model`, `providers.vision_model`, `providers.synthesis_model`, `providers.reassessment_model`
- Per-provider default models: `ollama.model` / `ollama.vision_model`, `providers.claude_model`, `providers.codex_model`, `providers.antigravity_model`, `providers.openai_model`, `providers.anthropic_model`, `providers.gemini_model`

Resolution order: operation-specific `providers.<op>_model` -> provider-specific default -> client default (`""`). Users may enter any valid model identifier supported by the upstream provider without waiting for an AKB release.

### Single-provider fully external example (no Ollama required)

```toml
[providers]
default = "claude-cli"
relevance_model = "haiku"
vision_model = "sonnet"
synthesis_model = "sonnet"
reassessment_model = "haiku"
allow_external = true
allow_external_images = true
allow_external_reassessment = true
allowed_external = ["claude-cli"]
fallback = "none"
```

### Model discovery (`akb providers models`)

```text
akb providers models ollama --json          # Local loopback /api/tags (zero external network)
akb providers models antigravity-cli --json # Auth-gated 'agy models' (requires allow_external + allowed_external)
akb providers models claude-cli --json      # Reports manual_or_default (zero inference, zero unauthorized calls)
```

### Exact model provenance

Every completed inference records `requested_provider`, `requested_model`, effective `provider`, effective `model`, `used_provider_default`, `model_reported_by_provider`, `provider_version`, `operation`, and `usage`—never fabricating a resolved model ID when a client does not report one.

## CLI management (`akb providers`)

```text
akb providers list --json
akb providers detect --json
akb providers status --json
akb providers describe ollama --json
akb providers models ollama --json
akb providers validate ollama --json
akb providers test ollama --yes --json
akb providers experimental status --json
akb providers experimental enable codex-cli --dry-run --json
akb providers experimental enable codex-cli --acknowledge-risks --json
akb providers experimental disable codex-cli --json
```

## External and experimental authorization

External providers fail closed by default. All **31** `providers.*` settings are marked `sensitive = true` in the configuration schema: the agent gateway and local MCP server redact them on read and refuse to modify them. Agent-mediated reassessment (`reassessment.execute`, `reassessment.resume`) remains strictly local-only.

### Experimental CLI providers (`codex-cli`, `antigravity-cli`)

Every experimental CLI execution requires:
1. External consent (`providers.allow_external = true`, provider in `providers.allowed_external`).
2. Experimental activation (`providers.allow_experimental = true`, provider in `providers.allowed_experimental`).
3. Version-bound durable risk acknowledgement (`akb providers experimental enable <id> --acknowledge-risks`), hashing `RESTRICTION_PROFILE_VERSION`, provider metadata, restriction profile, and detected CLI `--version`. Upgrades or unreadable versions fail closed (`risk_acknowledgement_required`).
4. Granular modality/operation gates: `providers.allow_experimental_text`, `providers.allow_experimental_images` (plus `allow_external_images`), `providers.allow_experimental_reassessment` (plus `allow_external_reassessment`), `providers.allow_experimental_fallback`, `providers.allow_experimental_bulk`.
5. **Supervised-only enforcement**: Unattended execution fails closed (`unattended_execution_denied`) even if `providers.allow_experimental_unattended = true`. `ProviderRouter(..., workload_authorization=WorkloadAuthorization(...))` enforces per-workload source IDs, provider, effective model, operations, evidence categories, request/failure budgets, expiration, revocation, and halts immediately (`owner_intervention_required`) on `unexpected_tool_event`.

## Provider-specific transport, tool auditing & limitations

- **`claude-cli`**: Text uses `stdin`; vision uses `--input-format stream-json --output-format stream-json --verbose` base64 image blocks over `stdin` with `--safe-mode --restricted --tools "" --strict-mcp-config --permission-prompts none` (zero filesystem tools enabled; NDJSON stream auditing rejects any `tool_use` block other than Claude Code's internal `StructuredOutput` schema wrapper). Validated formats: `.png`, `.jpg`, `.jpeg`, `.webp`, checked for extension, magic-byte header signatures (`\x89PNG`, `\xff\xd8\xff`, `RIFF....WEBP`), per-request image count (`MAX_IMAGES_PER_REQUEST = 1`), individual/aggregate raw size (`MAX_IMAGE`), encoded base64 size (`MAX_ENCODED_IMAGE_BYTES`), and total request size (`MAX_TOTAL_REQUEST_BYTES`) before dispatch (lightweight stdlib header validation, not full pixel-stream decoding).
- **Verification levels**: Individual provider text/vision requests are live-verified only where explicitly listed in the matrix above; single-provider fully external extraction and Ollama-free extraction/persistence/search/reassessment are **deterministically verified** (mocked external responses); fresh-environment live end-to-end fully external extraction is a Phase 13 release acceptance requirement.
- **`codex-cli` (`codex-cli 0.177.4`)**: Text via `stdin`; vision attaches a validated temporary image copy inside the isolated temp dir via `-i <tmp_img>` while preserving all 11 verified `--disable` flags (`shell_tool`, `unified_exec`, `apps`, `browser_use`, `browser_use_external`, `computer_use`, `hooks`, `plugins`, `remote_plugin`, `sleep_tool`, `view_image`) and `-s read-only`. Post-execution JSONL stream auditing fails closed (`unexpected_tool_event`).
- **`antigravity-cli` (`agy 1.5.31`)**: `agy -p` ignores `stdin` and `--disable-slash-commands` disables `--mode plan`, so AKB invokes `agy --output-format json --json-schema <file> --mode plan --sandbox --settings <empty> -p <prompt>` (`shell=False`, never `--dangerously-skip-permissions`) with a strict **24 KiB** prompt ceiling and a full command-line check (`28,000` chars on Windows via `subprocess.list2cmdline`, `64 KiB` on POSIX; oversized inputs fail closed with `invalid_request` rather than silently truncating). **Limitations**: (1) command-line arguments can be inspected by other authorized local processes on the same host (shell-free execution prevents shell injection, not process-list visibility); (2) `agy`'s JSON envelope does not currently expose tool-call telemetry (`tool_detection_mode = "unobservable_in_envelope"`, though `num_turns` is recorded); (3) `vision = False` because no official CLI image attachment flag is available without enabling filesystem tools.
- **Detection vs. prevention**: Stream/envelope auditing is post-execution detection, not an OS sandbox. Unexpected tool events fail closed (`unexpected_tool_event`), preserve prior validated knowledge, and never silently fall back.
- **Process-tree cleanup**: On timeout or output overflow, AKB performs best-effort tree termination (`taskkill /F /T /PID` + `proc.kill()` on Windows; `start_new_session=True` + `os.killpg` on POSIX). This improves cleanup, not filesystem/network isolation.

## Authentication and billing safety

Provider adapter contributors implement the `BaseProvider` contract and register a capability specification and trusted factory. Keep routing and workload authorization in the shared provider services. Verify model and modality discovery, restricted inference, provenance and denied dispatch with synthetic fixtures before proposing a provider for the built-in registry.

Use repeatable `--authorize-route OPERATION PROVIDER MODEL` flags on `akb queue run` to authorize independently configured external routes for a bounded invocation. For example, configure external relevance and synthesis separately and name both exact routes in the run.

```text
akb queue run --job <id> --no-download --max-requests 4 --authorize-route relevance openai-api <relevance-model> --authorize-route synthesis anthropic-api <synthesis-model>
```

For an authorized fallback, set `providers.fallback` to `explicit_external` and add `--authorize-fallback OPERATION PROVIDER MODEL`. The fallback uses that provider's configured model. A fallback after a confirmed external failure also needs room in the shared request and failure budgets. `--max-failures` defaults to one. Dispatch checks the live settings, evidence consent, operation, model, expiry and budget. Uncertain external outcomes still require reconciliation. The existing `--authorize-external` form remains available for a single provider. Exact grants expire and are never persisted. Vision requires `--allow-images` and the existing external image consent.

`akb queue watch` only runs local inference. Standard external, API and experimental providers are available through the applicable owner-authorized manual workflows. Foreground monitor sessions do not inherit supervised permission, and the local-only policy is checked at dispatch as well as during scheduling.

Mocked REST tests cover HTTP 429 and numeric or HTTP-date `Retry-After` parsing. The scheduler can record subscription and quota categories with an unknown reset time. Provider-specific CLI subscription-limit detection awaits live verification.

- Authenticated CLIs strip conflicting API-key and cloud-billing environment variables (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `CODEX_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `GOOGLE_GENAI_USE_VERTEXAI`).
- Traditional APIs read keys strictly from environment variables and use pinned HTTPS endpoints with proxies and redirects disabled (`NoRedirect`).

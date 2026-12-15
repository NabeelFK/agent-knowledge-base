# Intelligence Providers

AKB uses a provider-independent intelligence architecture that keeps **local Ollama** as the default and requires zero cloud accounts, zero API keys, zero paid subscriptions, and zero additional core runtime dependencies.

## Supported providers and capability matrix

| Provider ID | Type | Locality | Text | Vision | Structured JSON | Restricted Inference | Status |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `ollama` | Local daemon | `local` | Yes | Yes (model-dependent) | Native (`format`) | Yes | Default, live-verified locally |
| `claude-cli` | Authenticated CLI | `external` | Yes | No | Native (`--json-schema`) | Yes (`--safe-mode --restricted --tools ""`) | Optional, live-verified (2 synthetic turns) |
| `codex-cli` | Authenticated CLI | `external` | Yes | No | Native (`--output-schema`) | **No (blocked)** | Interface preserved; blocked because `-s read-only` still allows read-only shell/file tools and host skill discovery (Codex's AKB agent integration via `akb agents` is unaffected) |
| `gemini-cli` | Authenticated CLI | `external` | Yes | No | Planned | **No (blocked)** | Interface preserved; unverified / not installed |
| `antigravity-cli` | Authenticated CLI | `external` | Yes | No | Planned | **No (blocked)** | Interface preserved; lacks flags to disable built-in tools and global plugins |
| `openai-api` | REST API | `external` | Yes | Yes (model-dependent) | Native (`json_schema`) | Yes | Optional, mocked HTTP verification only |
| `anthropic-api` | REST API | `external` | Yes | Yes (model-dependent) | Native (`output_config`) | Yes | Optional, mocked HTTP verification only |
| `gemini-api` | REST API | `external` | Yes | Yes (model-dependent) | Native (`responseSchema`) | Yes | Optional, mocked HTTP verification only |

### Provider vs. model vs. adapter capabilities

AKB distinguishes:

1. **Provider-level capabilities**: Whether a backend supports local execution, text, vision, or native structured JSON.
2. **Adapter-level restrictions**: CLI adapters (`claude-cli`, `codex-cli`) currently accept text only and reject images before spawning a subprocess.
3. **Model-specific capabilities**: Local Ollama queries `/api/show` to confirm vision support; known text-only models (such as `o1-mini`, `o3-mini`, `gpt-3.5-*`, `claude-2*`) are rejected before transmission when vision is requested. AKB never silently discards images or substitutes another model.

## CLI management (`akb providers`)

```text
akb providers list --json
akb providers detect --json
akb providers status --json
akb providers describe ollama --json
akb providers validate ollama --json
akb providers test ollama --yes --json
```

- `list`, `detect`, `status`, `describe`, and `validate` are strictly read-only and never contact external networks or consume quota.
- `test <provider>` requires `--yes` for local providers and both `--allow-external` and `--yes` (plus explicit configuration authorization) for external providers.

## External authorization, disclosure, and billing safety

External providers fail closed by default. Sending evidence to an external provider requires all applicable controls:

- `providers.allow_external = true` in your owner-controlled TOML configuration.
- The provider ID explicitly listed in `providers.allowed_external`.
- `providers.allow_external_images = true` for any visual frame transmission.
- `providers.allow_external_reassessment = true` for external reassessment runs.
- Verified `restricted_inference = true` capability on the selected adapter.

All 19 `providers.*` settings are marked `sensitive = true` in the configuration schema: the agent gateway and local MCP server redact them on read and refuse to modify them. The `intelligence.external` permission is excluded from `disabled`, `read-only`, and `knowledge-editor` profiles. Agent-mediated reassessment (`reassessment.execute`, `reassessment.resume`) remains strictly local-only and fails closed with `external_access_denied` if an external provider or `explicit_external` fallback is configured, even if `intelligence.external` is granted.

### Owner-controlled external consent workflow

Consent is persisted in owner-controlled TOML configuration and gated separately by provider allowlist and evidence/operation category (text vs. images vs. reassessment). Allowing a provider in `allowed_external` never silently enables external image or reassessment transmission.

```text
# 1. Select an external provider for synthesis while keeping relevance/vision local
akb config set providers.synthesis claude-cli

# 2. Preview non-transmitting disclosure (consumes zero quota, sends zero evidence)
akb providers validate claude-cli --json
akb extract --dry-run --limit 5

# 3. Explicitly authorize external text processing for the selected provider
akb config set providers.allow_external true
akb config set providers.allowed_external claude-cli

# 4. Separately authorize images or reassessment only if explicitly desired
akb config set providers.allow_external_images true
akb config set providers.allow_external_reassessment true

# 5. Run bounded extraction or verify connectivity
akb providers test claude-cli --allow-external --yes --json
akb extract --limit 1 --no-download

# 6. Revoke external authorization at any time
akb config set providers.allow_external false
```

### Pre-transmission disclosure

Offline planning commands (`akb extract --dry-run`, `akb reassess plan`, `akb providers validate`) produce non-transmitting disclosure metadata naming the selected provider, model, locality, operation, evidence categories, image inclusion, approximate payload size, authorization status, and billing notice.

### Authentication and accidental API billing prevention

- **Authenticated CLI providers (`claude-cli`)** strip conflicting API key and cloud-billing environment variables (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_BASE_URL`, `CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, `CLAUDE_CODE_USE_FOUNDRY`, `OPENAI_API_KEY`, `OPENAI_BASE_URL`, `CODEX_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`) from child process environments so inherited variables cannot accidentally trigger metered API billing. AKB never reads, prints, copies, or stores CLI session tokens.
- **Traditional REST API providers** read credentials strictly from environment variables (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`)—never from `config.toml`—and send requests only to pinned official HTTPS endpoints with proxies and HTTP redirects disabled (`NoRedirect`).

## Hybrid routing and fallback policies

Configure per-operation providers in `[providers]`:

```toml
[providers]
default = "ollama"
relevance = "ollama"
vision = "ollama"
synthesis = "ollama"
reassessment = "ollama"
fallback = "none" # none | local_only | explicit_external
```

- `fallback = "none"` (default): never falls back automatically.
- `fallback = "local_only"`: falls back from a failed external provider to local `ollama` and records `fallback_from` in provenance. Never falls back from local `ollama` to an external provider.
- `fallback = "explicit_external"`: falls back only to another explicitly authorized external provider that supports the required capability.
- AKB never falls back on `external_access_denied` or `unsupported_capability`, and never retries HTTP 429 quota errors.

## Subprocess isolation and provenance

- CLI providers run with `shell=False`, explicit executable resolution, an isolated temporary working directory, untrusted evidence delivered via `stdin` (never argv, 2 MiB ceiling), and streaming byte ceilings on `stdout` (4 MiB) and `stderr` (512 KiB) that immediately terminate the immediate child process (`proc.kill()`) on overflow or timeout.
- **Process cleanup limitation**: `proc.kill()` terminates the immediate child process; descendant processes spawned by a non-cooperating child are not guaranteed to be terminated across all platforms without OS-level job objects/cgroups.
- `claude-cli` runs with `--safe-mode --restricted --tools "" --strict-mcp-config --mcp-config <empty> --setting-sources project --no-session-persistence --permission-prompts none`. These are application-level restrictions, not an operating-system sandbox (organization-managed policies/hooks, if present, still apply).
- Completed extractions record provider provenance (provider ID, type, locality, model, operation, timestamp, duration, `fallback_from`, and reported/measured usage) in `knowledge.json` (`providers`) and reassessment outcomes (`provider_provenance`). Failed reprocessing preserves previously validated knowledge records intact.

## Authoritative references (checked 2026-12-15)

- Claude Code CLI reference & noninteractive `-p` mode: <https://code.claude.com/docs/en/cli-reference>, <https://code.claude.com/docs/en/headless>
- Claude Code Pro/Max subscription vs. API billing: <https://code.claude.com/docs/en/overview>, <https://support.claude.com/en/articles/11145838-using-claude-code-with-your-pro-or-max-plan>
- OpenAI Codex CLI (`codex exec`, `-s read-only`, `--output-schema`): <https://developers.openai.com/codex/cli/reference>, <https://developers.openai.com/codex/noninteractive>
- Ollama local HTTP API (`/api/show`, `/api/chat`) and cloud settings: <https://docs.ollama.com/api>, <https://docs.ollama.com/faq>
- OpenAI Responses API (mocked / documentation-verified only): <https://platform.openai.com/docs/api-reference/responses>
- Anthropic Messages API (mocked / documentation-verified only): <https://docs.anthropic.com/en/api/messages>
- Google Gemini `generateContent` REST API (mocked / documentation-verified only): <https://ai.google.dev/api/generate-content>

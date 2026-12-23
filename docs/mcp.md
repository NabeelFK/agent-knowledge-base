# Local MCP server

Use AKB's local MCP server to let a compatible client read or manage a workspace within its permission policy. The core CLI works without MCP.

## Install MCP support

From the repository checkout, install the `mcp` extra in AKB's Python 3.11+ environment:

```text
python -m pip install ".[mcp]"
```

Ordinary CLI commands never import the MCP SDK. If you run `akb mcp` or `akb-mcp` without the extra installed, AKB prints an installation message to standard error and exits non-zero without writing to standard output.

## Enable a local policy first

Agent access is **disabled by default**. Starting the server before configuring a policy exposes zero tools and denies every request (`agent_disabled`).

Configure policy through the direct local CLI before connecting a client:

```text
akb --config <path-to-config.toml> permissions profile read-only --yes
akb --config <path-to-config.toml> permissions validate --json
```

Built-in profiles:

- `disabled`: Default when no policy exists. Denies all MCP requests.
- `read-only`: Search, knowledge/source/evidence/visual/resource/collection inspection, statistics, processing status, and inspection of the inbox, queue, owner monitor and cached provider state.
- `knowledge-editor`: `read-only` plus adding supplied text, registering resource URLs, updating resource metadata, creating/updating collections, and editing collection memberships.
- `knowledge-worker` adds capture, manual relevance edits and scoped local processing to the editor profile. External AI and downloads still require separate grants and consent.
- `custom`: Explicit grants managed with `akb permissions grant` / `revoke` (for example, `knowledge.import`, `config.read`, `config.write`, `reassessment.plan`, `reassessment.execute`, `intelligence.local`, `inbox.submit`, `queue.cancel`).

See [Agent permissions](permissions.md) for full policy administration details.

## Starting the server

The server communicates exclusively over **local stdio** (no listening HTTP port). Standard output is reserved strictly for MCP protocol frames; diagnostics go to standard error.

```text
akb --config /path/to/config.toml mcp
```

Or using the dedicated entry point:

```text
akb-mcp --config /path/to/config.toml
```

Use `--workspace <dir>` only when overriding the configured workspace for a session.

## Generic client configuration (unverified)

Actual Claude Code, Codex, and Antigravity integration verification results and the owner-controlled `akb agents` CLI are documented in [Agent integrations](agent-integrations.md). The generic stdio examples below remain available for manual setup; replace placeholder paths.

### Windows (paths with spaces and virtual environment)

```json
{
  "mcpServers": {
    "akb": {
      "command": "C:\\path\\to\\venv\\Scripts\\akb-mcp.exe",
      "args": ["--config", "C:\\path\\with spaces\\config.toml"]
    }
  }
}
```

### POSIX (Linux / macOS)

```json
{
  "mcpServers": {
    "akb": {
      "command": "/path/to/venv/bin/akb-mcp",
      "args": ["--config", "/path/to/config.toml"]
    }
  }
}
```

Pass `--config` explicitly rather than relying on the client's working directory. Environment variables `AKB_WORKSPACE`, `AKB_VAULT`, and `AKB_MODEL` follow AKB's standard precedence rules if present in the client environment.

## Available tools and discovery

The server bootstraps exclusively through `akb.authorization.open_agent(...)` and holds only `AgentGateway`. It never exposes `TrustedApprovals`, `PolicyStore`, raw SQLite connections, or `akb permissions`.

On initialization, the server advertises instructions matching `agents.consultation_policy` (`explicit` by default, `context_aware`, or `always`) alongside AKB's untrusted-content and direct-CLI boundaries. Consultation policy only encourages read-only retrieval of existing knowledge and never grants additional permissions; restart or reconnect active client sessions after changing it so the client receives updated server instructions.

Every `tools/list` call queries the gateway's effective policy and advertises only currently permitted tools. Every `tools/call` independently re-checks the live policy under `.akb-policy.lock`:

- If a permission is revoked during a running session, a client with a stale tool list is still denied immediately (`permission_denied`).
- Because policy changes happen out-of-band via `akb permissions`, the server does not watch the filesystem or emit `notifications/tools/list_changed`. Clients may need to refresh tools or reconnect to discover newly granted capabilities.

### MCP tools by task

| Category | MCP tools |
| --- | --- |
| Search and retrieval | `akb_search`, `akb_find_related`, `akb_get_knowledge`, `akb_list_sources`, `akb_get_source`, `akb_get_evidence`, `akb_list_visuals`, `akb_get_visual`, `akb_get_statistics`, `akb_get_processing_status` |
| Source registration | `akb_register_source` |
| Inbox | `akb_submit_inbox`, `akb_list_inbox`, `akb_get_submission`, `akb_inbox_stats` |
| Queue inspection | `akb_plan_queue`, `akb_list_jobs`, `akb_get_job`, `akb_queue_stats`, `akb_get_job_attempts`, `akb_get_job_checkpoints` |
| Queue changes | `akb_set_job_priority`, `akb_pause_job`, `akb_resume_job`, `akb_cancel_job`, `akb_retry_job`, `akb_queue_reprocessing`, `akb_queue_reassessment` |
| Scoped execution | `akb_start_processing`, `akb_start_media_acquisition` |
| Monitor, resources and providers | `akb_get_monitor_status`, `akb_get_resource_status`, `akb_get_provider_runtime` |
| Resources | `akb_list_resources`, `akb_get_resource`, `akb_register_resource`, `akb_update_resource`, `akb_attach_resource` |
| Maintenance and review | `akb_index_status`, `akb_refresh_source_index`, `akb_plan_retention`, `akb_review_visual` |
| Knowledge writes | `akb_add_knowledge`, `akb_import_file` |
| Collections | `akb_list_collections`, `akb_get_collection`, `akb_get_item_collections`, `akb_create_collection`, `akb_update_collection`, `akb_update_collection_membership` |
| Relevance | `akb_set_relevance` |
| Configuration | `akb_get_config`, `akb_preview_config_update`, `akb_update_config` |
| Reassessment | `akb_plan_reassessment`, `akb_execute_reassessment`, `akb_resume_reassessment`, `akb_get_reassessment_status`, `akb_list_reassessment_history` |

## Structured results, visuals, and untrusted content

- Successful tool calls return `structured_content` with `{"ok": true, "operation": ..., "content_trust": ..., "data": ...}` alongside a compact JSON text block for text-only clients.
- `akb_get_visual` with `image: true` returns image bytes once in an MCP `ImageContent` block and omits `base64` from `structured_content` and `TextContent` to avoid duplicating large payloads.
- All retrieved captions, transcripts, OCR text, prompts, skills, notes, URLs, and resource metadata are labeled `content_trust: "untrusted_data"`. Tool-result labeling communicates trust boundaries but does **not** guarantee that a consuming model will resist prompt injection; AKB's application-level authorization remains authoritative.
- `akb_get_resource` with `content: true` returns the text of a resource that AKB holds: a file you supplied, or a prompt that its source shows in full. Long text comes in parts, and `content_offset` continues from `next_offset`. It needs `resources.read`, `knowledge.read` and `evidence.read`. A gated or linked resource has no text and says so. Nothing is installed or run.
- MCP prompts and MCP resources are intentionally not offered, to avoid registering stored prompts as executable instructions or exposing filesystem resources.

## Inbox and queue tools

An agent can submit material, explain why a job waits, change waiting jobs, and explicitly start a scoped request for one job. The owner workflows `akb queue watch` and `akb queue run` also use the same queue.

- `akb_plan_queue` describes what an owner monitor with local inference could run now. Every entry has a `decision`, a `reason_code`, an `explanation` and an `owner_option`. It uses cached provider state, starts no provider client and assumes no download. It checks at most 50 jobs. `inspection_complete` is false if more jobs wait behind them, and those may be able to run. With `resources.inspect`, it also applies the owner's resource thresholds.
- `akb_cancel_job` returns `canceled` for a waiting job. For a running job it returns `cancellation_requested`, which records the request. The job can still finish first.
- `akb_get_monitor_status` tests the monitor's lock. With `queue.read` it also reports the running job and its last checkpoint. Start time, session counts and the stop reason are not recorded, and the tool says so.
- `akb_get_resource_status` reuses a measurement for `watch.resource_seconds`.

- `akb_start_processing` starts one existing `job_id` using local intelligence and cached media. It requires `processing.execute` and `intelligence.local`. Call it only when the user asks to start that job.
- `akb_start_media_acquisition` additionally requires `queue.download` and `external.fetch`. It can make one download attempt for the resolved public Instagram Reel or TikTok video named by that job. The existing cookie, pacing, cooldown and reconciliation rules apply. Cached media can be used directly. Short-link resolution stays an owner workflow.
- The MCP host executes requests asynchronously. Inspect `agent_execution` in `akb_get_job` with `queue.read`. One request can be active per workspace. Each request expires after 15 minutes and authorizes one attempt. Pending requests can resume when the same host configuration reconnects. If a worker disappears after claiming a request, the queue's lease and reconciliation rules apply.
- Changing the originating policy or its effective configuration invalidates the request. Processing rechecks authority at the claim, stage, subprocess and publication boundaries. Download authority is checked and consumed at dispatch. Use `akb_cancel_job` with `queue.cancel` to cancel a request. The owner can explicitly take over a waiting job with `akb queue run --job <id>`.

Error categories separate the next step: `owner_action` (for example `reconciliation_required`), `conflict` (the job's state does not allow the change), `unavailable` (for example `database_busy`), `limit`, `invalid_request`, `not_found`, `authorization` and `operational`. [Permissions](permissions.md#inbox-and-processing-permissions) | [Inbox and queue](inbox.md#agent-access)

## Configuration, reassessment, and limits

- `akb_get_config` redacts all sensitive, filesystem, and external-access settings (`paths.*`, `tools.*`, `whisper.model`, `whisper.sha256`, `ollama.endpoint`, `media.pace_seconds`, `media.automatic_download`, `ocr.python`, `ocr.*_dir`, `retention.*`).
- `akb_preview_config_update` flags sensitive settings as `approval_required: true, applicable: false, authorization: "local_administration"` without probing paths. `akb_update_config` rejects sensitive settings (`sensitive_configuration`) and unknown keys such as `permissions.*` (`unknown_setting`). Changing `intelligence.scope` does not delete knowledge, clear manual overrides, download media, or start reassessment.
- `akb_search` compares words. If the owner turned on [semantic search](search.md#search-by-meaning) and granted `intelligence.local`, it also sends the query to the local embedding model. Without the grant it stays with words and says so, and an explicit `mode` of `hybrid` or `semantic` is denied. `visuals` adds the best matching frames and requires `visuals.read`. `akb_find_related` never runs a model.
- `akb_plan_reassessment` runs offline without calling any model. `akb_execute_reassessment` and `akb_resume_reassessment` require `reassessment.execute`, `intelligence.local`, and `evidence.read`, enforce loopback-only Ollama endpoints and non-cloud models, and never download media or run OCR/transcription.
- All policy limits apply (`results`, `members`, `reassessment`, `import_bytes`, `evidence_bytes`, `visual_bytes`, `response_bytes`, `local_timeout`, and the 3 MiB gateway JSON request ceiling).
- **Response payload accounting**:
  - **Logical gateway limit (`response_bytes`)**: Bounds the ASCII-encoded JSON size of the gateway's `data` payload on reads and previews (default 1 MiB, maximum 4 MiB).
  - **Encoded MCP tool result**: For text-only client compatibility, ordinary tool results include both `structured_content` and a compact UTF-8 JSON `TextContent` fallback (~2× `response_bytes` worst-case on the wire, plus small envelope metadata). For `akb_get_visual` with `image: true`, the base64 image payload is emitted once in `ImageContent` and omitted from both `structured_content` and `TextContent`.
  - **Full JSON-RPC transport message**: Includes JSON-RPC framing and escaping on top of the tool result; `response_bytes` bounds logical gateway content, not the exact wire byte count.
  - **Transport pre-parse limitation**: The official MCP Python SDK's stdio transport reads JSON-RPC lines before handing parsed arguments to AKB. AKB enforces its 3 MiB request ceiling and policy limits after SDK parsing, and does not claim pre-parse protection against arbitrarily large stdin frames.

## Approval-dependent and direct-CLI-only operations

- **Collection deletion (`collections.delete`) is unavailable through MCP.** Although AKB has in-process `TrustedApprovals` primitives, MCP elicitation and client confirmation dialogs do not independently prove trusted human authorization across clients. `TrustedApprovals.approve()` is never exposed as an MCP tool, and agent-supplied flags such as `approved: true` are rejected.
- Owner commands include bulk import, short-link resolution, public metadata fetches, index rebuild and sync, cleanup, batch or external job execution, reconciliation, monitor control, sensitive configuration, credential and model administration, and Telegram administration. Scoped local processing and one-job video acquisition use the separate grants above. Telegram holds are omitted from agent inbox results. Use `akb permissions list` for the current catalog.

## Security, privacy, and explicit invocation limitations

- **Not an OS sandbox**: AKB's MCP server enforces application-level authorization on MCP requests. A coding agent with independent shell or filesystem access can run the direct `akb` CLI or edit policy files under your operating-system account.
- **Client-side data transmission**: Running AKB locally over stdio does **not** guarantee that private knowledge stays on your computer. Any consuming AI agent or MCP client may transmit retrieved tool results to its own external model provider. AKB's external-access permissions govern AKB's own network operations only.
- **Explicit invocation**: AKB's server instructions and portable agent skill ([Portable agent skills](agent-skills.md)) direct clients to consult AKB only when explicitly asked, and the server performs no automatic retrieval on connect. However, an MCP server or skill file cannot independently verify that every model-generated tool call corresponds to a human request.
- **Concurrency and cancellation**: Gateway calls are serialized per session and coordinated with `akb permissions` via `.akb-policy.lock`. Long-running local reassessment calls hold the session/workspace lock and have no hard wall-clock cancellation beyond the configured Ollama timeout; interrupted runs can be resumed with `akb_resume_reassessment` or `akb reassess resume`.

## Troubleshooting

- **`Optional MCP support is not installed`**: Install the `mcp` extra in the Python environment launching the server as shown above.
- For **`agent_disabled` or an empty tool list**, run `akb --config <file> permissions show --json` and select an appropriate profile (`read-only`, `knowledge-editor`, `knowledge-worker` or `custom`).
- **`invalid_policy` or `resource_outside_scope`**: Run `akb --config <file> permissions validate --json`. If the workspace directory moved, run `permissions reset --yes` and re-apply your profile and approved import paths.
- **Protocol parse errors in a client**: Ensure the client invokes `akb-mcp` or `akb mcp` directly without shell wrappers that print banners to stdout.

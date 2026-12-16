# Persistent Inbox and Durable Processing Queue

AKB includes a local SQLite-backed persistent inbox (`akb inbox`) and durable processing job queue (`akb queue`) built directly into `state.sqlite3` (schema version 7) with zero external queue dependencies.

The persistent inbox, manual worker and foreground monitor share the same queue, leases, checkpoints and reconciliation controls in schema v7. Use `akb queue plan` for provider-aware planning and `akb providers runtime` for cached cooldown observations.

## Relationship to existing AKB state

The inbox and queue coordinate existing AKB state without duplicating extracted knowledge or evidence:

1. **Inbox submission (`inbox_submissions`)**: Durable, versioned (`schema_version = 1`) record of an explicit user or future capture submission (`url`, `file`, `text`, or `source_ref`). Preserves submission provenance, user notes, collection associations, and distinguishes untrusted caller `origin` labels from trusted `runtime_channel`.
2. **Registered source (`sources`)**: Canonical source record created or reconciled offline via existing source adapters (`akb.ingestion`) or content-hashed manual staging (`manual-<sha256[:24]>`).
3. **Processing job (`processing_jobs`)**: Durable work item referencing a canonical `source_id` and `job_type` (`extract`, `reprocess`, `ingest_file`, `reassess`). A partial unique SQLite index (`jobs_active_unique`) guarantees at most one active job per `(source_id, job_type)` even under concurrent submissions.
4. **Processing attempt (`processing_attempts`)**: Per-claim execution history bound to an `owner_id` and unique `lease_token`.
5. **Completed knowledge (`records`, `knowledge.json`, `evidence.json`)**: Remains authoritative. A `completed` job records `outcome_summary` so a finished job never falsely implies extraction succeeded if the underlying source was `incomplete` or `irrelevant`.

## Job lifecycle and transitions

Supported states: `queued`, `deferred`, `running`, `paused`, `retry_wait`, `blocked`, `completed`, `failed`, `canceled`.

- **Active states**: `queued`, `deferred`, `running`, `paused`, `retry_wait`, `blocked`.
- **Retryable states** (explicit `akb queue retry <job-id>`): `failed`, `canceled`, `retry_wait`, `blocked`.
- **Terminal state**: `completed` (no further transitions; resubmitting an already-completed source without `--reprocess` records a `deduplicated` submission with `job_action: "already_completed"` and never silently reprocesses completed knowledge; pass `--reprocess` to queue a distinct `reprocess` job).
- **Running cancellation**: `akb queue cancel <job-id>` cancels non-running jobs immediately and sets `cancel_requested = 1` on `running` jobs.
- **Worker ownership & expired lease reconciliation contract**:
  - An expired lease does **not** prove the previous worker or external subprocess has stopped.
  - `reclaim_expired_leases(...)` (also invoked inside `claim_next_job(...)` under `BEGIN IMMEDIATE`) transitions expired `running` jobs to `blocked` (`blocked_reason = "lease_expired_reconciliation_required"`), clears `owner_id`/`lease_token`/`lease_expires_at`, and marks the interrupted attempt `lease_expired`.
  - Expired jobs are **never** automatically redispatched, and ordinary `akb queue retry <job-id>` refuses reconciliation-required jobs (`reconciliation_required`).
  - Run `akb queue reconcile <job-id> --dry-run` to inspect checkpoints and any uncertain external dispatch markers (`job_dispatch_markers`), then explicitly confirm prior execution stopped with `akb queue reconcile <job-id> --confirm-stopped --resolution requeue|fail|cancel`. Live reconciliation acquires `processor_lock(config.workspace)` so it cannot unblock a job while an active worker holds the workspace lock.
  - During `akb queue run`, a background heartbeat thread renews the active lease via its own SQLite connection (never holding a write lock across processing) and polls `cancel_requested`. `verify_active_ownership(...)` fences pipeline boundaries—including immediately before `store_record` (`knowledge.json`/`review.json`), before every external provider dispatch, and before derived SQLite/FTS/note publication—and `renew_lease(...)`/`complete_attempt(...)` reject stale or expired leases (`job_ownership_mismatch`).

## Manual queue execution, checkpoints, and recovery (Phase 8.2)

- **Bounded execution**: `akb queue run` executes at most `inbox.default_run_limit` (`3`) eligible jobs by default (override with `--limit N` or target one eligible job with `--job <job-id>`, which never bypasses pause, cancel, cooldown, authorization, or reconciliation guards). Direct CLI concurrency is protected by `processor_lock(config.workspace)`.
- **Provider-aware scheduling & fairness (Phase 8.3)**:
  - `akb queue plan` (and `akb queue run --dry-run`) evaluates up to `inbox.max_schedule_inspect` (`50`) jobs in priority order without claiming jobs, migrating the database, or contacting providers, returning explicit scheduling decisions (`ready`, `ready_local`, `deferred_cooldown`, `deferred_eligible_at`, `blocked_authorization`, `blocked_authentication`, `blocked_billing`, `blocked_configuration`, `blocked_experimental_supervision`, `blocked_reconciliation`, `blocked_provider_unavailable`).
  - During `akb queue run`, the scheduler can look past jobs blocked by cooldown, authorization or billing and run eligible local or finalization-only work. It inspects at most `4 * inbox.max_schedule_inspect` candidates per selection and consumes no attempts on skipped jobs. A blocked prefix longer than this window may still hide eligible work.
  - **Cached provider runtime state (`provider_runtime_state`)**: stores non-secret runtime observations (`availability`, `cooldown_until`, `cooldown_source` [`retry_after` | `provider_reset` | `local_backoff` | `unknown_reset` | `manual_clear`], `retry_time_known`, `owner_action_required`, `observed_at`). Inspect via `akb providers runtime [provider] --json` and clear explicitly via `akb providers clear-cooldown <provider>` (preserves diagnostic history and never grants authorization). AKB never uses inference calls as health probes, never fabricates upstream quota or reset times, and keeps `owner_action_required` jobs blocked (`blocked_provider_unavailable`) even after the conservative `unknown_reset` deferral expires until the owner clears or resolves the condition.
  - **Live per-dispatch authorization, owner CLI workflow & fallback safety**: `authorize_dispatch(...)` reloads the selected configuration file before every external dispatch (failing closed on unreadable or invalid config) so cross-process consent revocations take effect immediately. It re-checks current consents (`allow_external`, `allow_external_images`, `allow_external_reassessment`), experimental supervised-only restrictions (`unattended_execution_denied`), and ephemeral invocation-scoped `WorkloadAuthorization` (expiry, revocation, source/operation/provider/model/evidence-category bounds, and per-request budget consumed before dispatch and never restored on uncertain outcomes). Owners authorize bounded external queue execution via explicit flags on `akb queue run` (`--authorize-external <provider> --max-requests <N> [--auth-ttl-seconds 300] [--allow-images] [--auth-model <model>]`); authorizations are never persisted or exposed through MCP. `ProviderRouter` refuses automatic fallback on uncertain/timeout/auth/billing errors and runs the same live authorization and dispatch hooks on both primary and fallback paths.
  - An invocation authorizes one external provider. A configured external fallback needs explicit authorization for that provider, so external-to-external failover is unavailable under the current single-provider authorization. The request and failure limits apply across jobs in the invocation. Bounded REST dispatch makes one transport attempt per marker, with any allowed queue retry passing through authorization again.
  - Submit queued reassessment with `akb inbox add --source-id <id> --reassess`. It uses captions and cached evidence and preserves manual overrides, scope provenance and completed knowledge. Inference runs outside the write transaction. The publication transaction checks lease ownership and cancellation before writing the decision. Recover an interrupted queued reassessment through the queue. Direct reassessment runs continue to use `akb reassess resume`.
- **Durable checkpoints (`job_checkpoints`)**: Records metadata and SHA-256 artifact references (never raw transcripts, OCR, images, or knowledge text) across `source_validated`, `staged_verified`, `provider_authorized` (historical readiness metadata only—never a reusable permission grant), `evidence_extracted`, `knowledge_published`, and `derived_finalized`.
- **Validation & invalidation**: `validate_checkpoint(...)` verifies artifact existence, SHA-256 integrity, source payload digest, stage-specific config/provider/model fingerprint, pipeline schema version, and dependency validity. If `knowledge_published` is valid and `derived_finalized` previously failed (`finalization_failed`, distinguishable from extraction failure), recovery resumes directly at `derived_finalized` without repeating synthesis or inference.
- Each external inference request has its own dispatch marker with the operation, provider and model. `dispatched` records intent before the request, `failed` can record a known rejection, and `response_received` records the provider response. A completed pipeline cannot establish which individual responses were durably accepted, so these responses retain `response_received`. If a run stops before the response window closes, unresolved markers block claims and ordinary retry even after provider cooldown expires. Owner reconciliation clears the execution block while preserving an `uncertain` history entry. A confirmed requeue may execute a remote request again. Local Ollama calls omit external markers, and media acquisition retains a separate job-level marker.
- **Reprocessing**: Failed reprocessing never overwrites existing completed `knowledge.json`. Normal cached reprocessing reuses valid model/evidence caches; pass `--fresh` to repeat model inference.

## Foreground continuous monitoring

```text
akb queue watch --dry-run --json
akb queue watch --max-jobs 5 --max-runtime-seconds 1800
akb queue watch --exit-when-idle --write-note
akb queue watch --json
akb queue monitor-status --json
```

Submit through the existing `akb inbox add` commands while the monitor is running. The monitor sees durable submissions on its next poll, applies priority among eligible candidates and runs one job at a time. It stays in the foreground. Media access uses existing local evidence by default. `--allow-download` permits supported media acquisition under the existing limits and reconciliation rules.

The monitor opens a short read-only connection per idle poll. Waiting grows from `watch.poll_seconds` to `watch.idle_poll_seconds` and can shorten for a known eligibility time. Every wait ends within the configured polling bound so newly submitted unrelated work can be discovered. Resource waits reuse fresh observations. The existing bounded inspection window applies. An unusually long prefix of blocked candidates can delay runnable work.

A workspace session lock admits one monitor. The existing processor lock protects active jobs and permits safe owner processing while the monitor is idle. The monitor waits if a processor already owns the workspace. The OS releases locks when a process exits. A lock file can remain as the stable lock target. `monitor-status` probes that lock to report whether a session is active. Durable job and checkpoint detail remains available through `queue status`, `queue attempts`, and `queue checkpoints`.

Monitor JSON output is JSON Lines, one status or progress object per line. It includes a monitor and workspace identifier, timestamps, lifecycle state, applicable job/source/stage, reason codes, eligibility, sampled resource conditions, counters and stop reason. Typical states are `starting`, `idle`, a wait state for eligibility, cooldown, authorization, resources or the processor lock, `paused_by_schedule`, `processing`, `settled`, `stopping`, `stopped` and `failed`. Identical idle states are coalesced. The counters report claimed attempts, durable job outcomes and distinct blocked or deferred jobs observed in the session.

`--max-jobs` counts claimed attempts, including retries and failed attempts. `--max-runtime-seconds` stops new claims after the limit and lets the current job settle. `--exit-when-idle` exits when the current scan has no runnable work, including when queued work is deferred. These limits do not grant external authority. Dry-run uses read-only queue inspection and may perform short local resource measurements. It creates no session, claims or attempts.

### Authorization and configuration

Continuous inference uses local providers only. Explicitly authorize standard or API inference through bounded manual `akb queue run`. Experimental Codex and Antigravity inference requires the existing supervised manual workflow. Configured consent, historical authorization, fallback selection and cooldown expiration cannot grant a continuous session inference authority. Cached provider cooldowns and owner-required resets can delay affected jobs while runnable local work continues. Idle polling does not start model clients or probe inference.

The CLI reloads the selected configuration before each cycle. Routing, resource thresholds, polling, and processing windows take effect for subsequent jobs. Workspace and vault changes require restarting the session. Each active job uses its admitted settings. Manual external execution retains live consent checks at its dispatch boundaries.

### Resources, shutdown and recovery

Available memory, free disk and optional NVIDIA VRAM measurements are admission checks. They do not enforce allocations. Unavailable measurements defer jobs that require an enabled threshold. The workspace, configured output vault and applicable temporary volume are checked separately. Text work omits OCR and GPU requirements. Valid finalization checkpoints and manual irrelevance bypass inference memory and GPU thresholds. Synthetic resource observations exercise low-space and low-memory paths without filling a real disk.

The daily processing window uses local wall-clock time with an inclusive start and exclusive end. A window such as `22:00-06:00` spans midnight. DST repeats or skips local times according to the system clock. A running job can finish after the window closes.

The first Ctrl+C, POSIX SIGTERM, or Windows console break stops new claims and lets the active job settle. A repeated request asks the worker to cancel its current job. `akb queue cancel` also requests active cancellation. Controlled downloader, FFmpeg/Whisper, OCR and provider CLI subprocesses check cancellation while waiting. POSIX sends SIGTERM to the owned process group and can escalate. Windows uses a Job Object where assignment is available and falls back to bounded best-effort tree termination. Child processes that leave their group or start before Windows assignment may escape cleanup. In-flight HTTP calls may finish or time out before cancellation is observed. AKB leaves the shared Ollama server running.

The worker checks cancellation and ownership before authoritative publication. Published knowledge and its valid checkpoint can be reused when cancellation arrives before derived finalization. Safe finalization already in progress can settle. A killed CLI or an interrupted external media operation leaves uncertainty where applicable. Review those markers and confirm stopped execution with `akb queue reconcile --confirm-stopped` before requeue. A forced stop can leave a lease for expiry and explicit reconciliation. Recovery applies existing retention rules, and the monitor performs no additional automatic cleanup.

Queue requests honor the configured Ollama keep-alive. The default requests unload after use. AKB holds no idle provider connection and leaves shared model eviction to Ollama. OCR runs in owned child processes. There is no hard CPU quota or parallel inference.

## Local file staging and crash consistency

- Local file submissions (`akb inbox add --file <path>`) accept only regular UTF-8 `.txt`/`.md`/`.markdown` files and `.png`/`.jpg`/`.jpeg`/`.webp` images (with magic-byte header validation), rejecting executables, directories, symlinks, junctions, and hardlinks.
- Accepted files are hashed (SHA-256) and atomically staged (`mkstemp` + `fsync` + `os.replace`) into `<workspace>/inbox/staged/<sub_id><ext>` without modifying or deleting the original user file.
- **Duplicate local content**: Repeated submissions of identical file content reuse the same canonical `manual-<sha256[:24]>` source ID, reuse any active job (or record `already_completed` if already completed), and reuse the existing verified staged file on disk (preventing uncontrolled duplicate staging growth) while preserving each submission's own provenance row, notes, and collection associations. `inbox stats` reports `unique_staged_files` and deduplicated `staged_bytes`.
- **Transaction boundaries & recovery**:
  - For every submission type, source registration/lookup, job enqueue/reuse, collection membership attachment, and submission recording commit inside **one** SQLite `BEGIN IMMEDIATE` transaction. A failure leaves none of them behind.
  - If the database transaction fails after staging a brand-new file, AKB best-effort removes only the newly created staged file (never pre-existing staged copies or original user files). Any staged file left unreferenced after an abrupt hard crash is detectable via `find_orphaned_staged_files(...)` without deleting uncertain user files.
  - `verify_staged_file(...)` requires non-empty `content_sha256` metadata and rejects missing (`staged_missing`) or altered (`changed_file_content`) staged files before processing. Staged files become eligible for cleanup only after Phase 8.2+ processing completes or an explicit retention sweep confirms no active job references them.

## SQLite durability and concurrency notes

- **Production defaults**: AKB opens `state.sqlite3` with SQLite's standard `DELETE` journal mode and `FULL` synchronous durability (`PRAGMA foreign_keys = ON`, `PRAGMA temp_store = MEMORY`). Phase 8.1 preserves these defaults unchanged.
- The monitor retains DELETE journaling and FULL synchronization on the default database. Controlled local tests compared DELETE + FULL, WAL + FULL and WAL + NORMAL under the same synthetic scheduling, FTS and queue writes. WAL reduced some write latencies and added sidecars and checkpoint handling. NORMAL has different power-loss durability. These tests used local filesystems and abrupt process exit. They give no evidence for network or synced directories and do not simulate power loss. Keep backups consistent by stopping active writers or using a SQLite backup mechanism that includes committed data.

## CLI commands

```text
akb inbox add https://github.com/owner/repo --priority 75 --collection "Refs" --note "Review later"
akb inbox add --file notes.md --dry-run --json
akb inbox add --text "Spring duration 280ms" --title "Spring timing"
akb inbox add --source-id instagram-abc123 --reprocess
akb inbox add --source-id instagram-abc123 --reassess
akb inbox list --status accepted --limit 25 --json
akb inbox get <submission-id> --json
akb inbox stats --json

akb queue list --state queued --json
akb queue get <job-id> --json
akb queue status --json
akb queue priority <job-id> 90 --dry-run --json
akb queue pause <job-id>
akb queue resume <job-id>
akb queue cancel <job-id>
akb queue retry <job-id>
akb queue attempts <job-id> --json
akb queue checkpoints <job-id> --json
akb queue reconcile <job-id> --dry-run --json
akb queue reconcile <job-id> --confirm-stopped --resolution requeue --json
akb queue plan --limit 10 --json
akb queue run --dry-run --json
akb queue run --limit 1 --no-download --write-note --json
akb queue run --job <job-id> --json
akb queue run --job <job-id> --authorize-external claude-cli --max-requests 2 --auth-ttl-seconds 300 --json
akb providers runtime --json
akb providers clear-cooldown claude-cli --dry-run --json
```

- `--dry-run` and read-only inspection commands (`inbox list|get|stats`, `queue list|get|status|attempts`) never create or migrate a database, stage files, contact external networks, or initialize intelligence providers.
- Opening an older v1–v6 database read-only returns `migration_required`; any writable inbox/queue command upgrades additively to schema v7 while preserving all existing sources, knowledge, collections, resources, decisions, reassessment history, checkpoints, and FTS5 indexes.

## Configuration (`[inbox]`)

- `inbox.default_priority` (`50`, `0–100`)
- `inbox.max_submission_bytes` (`10485760` / 10 MiB, `1024–52428800`, sensitive)
- `inbox.default_max_attempts` (`3`, `1–10`, sensitive)
- `inbox.default_list_limit` (`50`, `1–500`)
- `inbox.lease_seconds` (`300`, `10–3600`, sensitive)
- `inbox.default_run_limit` (`3`, `1–20`)
- `inbox.lease_renew_seconds` (`60`, `5–600`, sensitive; validated to satisfy `lease_renew_seconds * 2 <= lease_seconds`)
- `inbox.retry_backoff_seconds` (`60`, `5–3600`, sensitive; validated `<= max_retry_backoff_seconds`)
- `inbox.max_retry_backoff_seconds` (`1800`, `10–86400`, sensitive)
- `inbox.unknown_reset_defer_seconds` (`900`, `60–86400`, sensitive)
- `inbox.max_schedule_inspect` (`50`, `1–200`)

## Authorization boundaries and provider compatibility

- Submitting an inbox item or creating/retrying a queue job **never** authorizes external transmission, downloads media, or initializes Ollama or external providers.
- No credentials, OAuth tokens, or reusable external approvals are persisted in queue tables; persisted errors are sanitized and bounded.
- Queue jobs store only a non-secret `config_fingerprint` of effective routing; future Phase 8.2/8.3 workers will re-check `provider_readiness(...)`, external consent, experimental risk acknowledgements, and `WorkloadAuthorization` at execution time across all three intelligence modes (`fully_local`, `hybrid`, `fully_external`).

## Agent access

An agent with the matching permissions can submit material, inspect the queue and change waiting jobs through MCP. It cannot run a job. A typical arrangement is:

1. Grant what you want to delegate: `akb permissions grant inbox.submit --yes`.
2. Ask the agent to add something to AKB. It receives a submission ID and a job ID.
3. Run `akb queue watch`. The monitor processes new submissions with local inference.
4. Ask the agent for the job's state, or search the finished knowledge.

Submissions from an agent carry the `agent` channel, which the CLI never records. `akb inbox get` shows it as `runtime_channel`.

Some work stays with you:

| Situation | What you can run |
| --- | --- |
| The job needs an external provider | `akb queue run --job <job-id> --authorize-external <provider> --max-requests <n>` |
| A video has not been downloaded | `akb queue run --job <job-id>` or `akb queue watch --allow-download` |
| An earlier outcome is uncertain | `akb queue reconcile <job-id> --dry-run`, then `--confirm-stopped` |
| A cooldown should end early | `akb providers clear-cooldown <provider>` |

A job with an uncertain outcome keeps that mark when you pause it, cancel it or change its priority. An agent cannot make even these changes. Resuming, retrying, or queueing other work for the same source waits until you reconcile it, and so does resolving a short link. The monitor skips such a source and continues with other work. The hold applies to one registered source. AKB cannot tell offline that another link leads to the same content. Direct owner commands outside the queue, such as `akb extract` and `akb reassess run`, do not check this mark. [Agent permissions](permissions.md#inbox-and-processing-permissions) | [MCP tools](mcp.md#inbox-and-queue-tools)

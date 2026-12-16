# Persistent Inbox and Durable Processing Queue

AKB includes a local SQLite-backed persistent inbox (`akb inbox`) and durable processing job queue (`akb queue`) built directly into `state.sqlite3` (schema version 5) with zero external queue dependencies.

> **Current scope (Phase 8.1–8.2)**: AKB provides durable submission, immutable local file staging, deduplication, job persistence, priority/pause/resume/cancel/retry management, atomic worker leases with background heartbeat renewal, stale-worker publication fencing, durable stage checkpoints (`schema_version = 6`), external dispatch-intent markers, explicit expired-lease reconciliation, and bounded manual queue execution (`akb queue run`). Provider-aware scheduling/cooldowns, continuous background monitoring (`queue watch`), MCP queue mutations, and mobile capture belong to later Phase 8–9 stages (8.3–8.5, 9).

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

- **Bounded execution**: `akb queue run` executes at most `inbox.default_run_limit` (`3`) eligible jobs by default (override with `--limit N` or target one eligible job with `--job <job-id>`, which never bypasses pause, cancel, or reconciliation guards). Direct CLI concurrency is protected by `processor_lock(config.workspace)`. `reassess` jobs remain handled by `akb reassess` (`unsupported_operation` in Phase 8.2; deferred to Phase 8.3).
- **Durable checkpoints (`job_checkpoints`)**: Records metadata and SHA-256 artifact references (never raw transcripts, OCR, images, or knowledge text) across `source_validated`, `staged_verified`, `provider_authorized` (historical readiness metadata only—never a reusable permission grant), `evidence_extracted`, `knowledge_published`, and `derived_finalized`.
- **Validation & invalidation**: `validate_checkpoint(...)` verifies artifact existence, SHA-256 integrity, source payload digest, stage-specific config/provider/model fingerprint, pipeline schema version, and dependency validity. If `knowledge_published` is valid and `derived_finalized` previously failed (`finalization_failed`, distinguishable from extraction failure), recovery resumes directly at `derived_finalized` without repeating synthesis or inference.
- **Per-operation external dispatch uncertainty (`job_dispatch_markers`)**: Records non-secret dispatch-intent markers per individual external provider request (`external_relevance`, `external_vision`, `external_synthesis`) and media acquisition (`media_acquisition`), while re-checking live authorization before every external call. Local `ollama` calls are never recorded as billable external dispatch markers. Interrupted or failed external calls mark `quota_uncertain = 1` and block the job (`external_outcome_uncertain`) for explicit reconciliation. AKB does not claim exactly-once external execution.
- **Reprocessing**: Failed reprocessing never overwrites existing completed `knowledge.json`. Normal cached reprocessing reuses valid model/evidence caches; pass `--fresh` to repeat model inference.

## Local file staging and crash consistency

- Local file submissions (`akb inbox add --file <path>`) accept only regular UTF-8 `.txt`/`.md`/`.markdown` files and `.png`/`.jpg`/`.jpeg`/`.webp` images (with magic-byte header validation), rejecting executables, directories, symlinks, junctions, and hardlinks.
- Accepted files are hashed (SHA-256) and atomically staged (`mkstemp` + `fsync` + `os.replace`) into `<workspace>/inbox/staged/<sub_id><ext>` without modifying or deleting the original user file.
- **Duplicate local content**: Repeated submissions of identical file content reuse the same canonical `manual-<sha256[:24]>` source ID, reuse any active job (or record `already_completed` if already completed), and reuse the existing verified staged file on disk (preventing uncontrolled duplicate staging growth) while preserving each submission's own provenance row, notes, and collection associations. `inbox stats` reports `unique_staged_files` and deduplicated `staged_bytes`.
- **Transaction boundaries & recovery**:
  - For file, text, and existing-source submissions, source registration/lookup, job enqueue/reuse, collection membership attachment, and submission recording commit inside **one** SQLite `BEGIN IMMEDIATE` transaction.
  - For URL submissions, `ingestion.register_url` registers/reconciles the source idempotently, and job enqueue/reuse, collection membership, and submission recording commit inside one subsequent `BEGIN IMMEDIATE` transaction; a registered source without a job can always be reconciled safely by resubmitting.
  - If the database transaction fails after staging a brand-new file, AKB best-effort removes only the newly created staged file (never pre-existing staged copies or original user files). Any staged file left unreferenced after an abrupt hard crash is detectable via `find_orphaned_staged_files(...)` without deleting uncertain user files.
  - `verify_staged_file(...)` requires non-empty `content_sha256` metadata and rejects missing (`staged_missing`) or altered (`changed_file_content`) staged files before processing. Staged files become eligible for cleanup only after Phase 8.2+ processing completes or an explicit retention sweep confirms no active job references them.

## SQLite durability and concurrency notes

- **Production defaults**: AKB opens `state.sqlite3` with SQLite's standard `DELETE` journal mode and `FULL` synchronous durability (`PRAGMA foreign_keys = ON`, `PRAGMA temp_store = MEMORY`). Phase 8.1 preserves these defaults unchanged.
- **WAL tradeoffs (deferred to Phase 8.4)**: Enabling `WAL` + `NORMAL` significantly increases bulk write throughput for thousands of queued items, but trades strict power-loss durability of the most recent uncommitted WAL checkpoint and introduces `-wal`/`-shm` sidecar files that must be considered during backups and multi-process access. Any optional WAL tuning is deferred to Phase 8.4 continuous monitoring.

## CLI commands

```text
akb inbox add https://github.com/owner/repo --priority 75 --collection "Refs" --note "Review later"
akb inbox add --file notes.md --dry-run --json
akb inbox add --text "Spring duration 280ms" --title "Spring timing"
akb inbox add --source-id instagram-abc123 --reprocess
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
akb queue run --dry-run --json
akb queue run --limit 1 --no-download --write-note --json
akb queue run --job <job-id> --json
```

- `--dry-run` and read-only inspection commands (`inbox list|get|stats`, `queue list|get|status|attempts`) never create or migrate a database, stage files, contact external networks, or initialize intelligence providers.
- Opening an older v1–v4 database read-only returns `migration_required`; any writable inbox/queue command upgrades additively to schema v5 while preserving all existing sources, knowledge, collections, resources, decisions, reassessment history, and FTS5 indexes.

## Configuration (`[inbox]`)

- `inbox.default_priority` (`50`, `0–100`)
- `inbox.max_submission_bytes` (`10485760` / 10 MiB, `1024–52428800`, sensitive)
- `inbox.default_max_attempts` (`3`, `1–10`, sensitive)
- `inbox.default_list_limit` (`50`, `1–500`)
- `inbox.lease_seconds` (`300`, `10–3600`, sensitive)
- `inbox.default_run_limit` (`3`, `1–20`)
- `inbox.lease_renew_seconds` (`60`, `5–600`, sensitive; validated to satisfy `lease_renew_seconds * 2 <= lease_seconds`)

## Authorization boundaries and provider compatibility

- Submitting an inbox item or creating/retrying a queue job **never** authorizes external transmission, downloads media, or initializes Ollama or external providers.
- No credentials, OAuth tokens, or reusable external approvals are persisted in queue tables; persisted errors are sanitized and bounded.
- Queue jobs store only a non-secret `config_fingerprint` of effective routing; future Phase 8.2/8.3 workers will re-check `provider_readiness(...)`, external consent, experimental risk acknowledgements, and `WorkloadAuthorization` at execution time across all three intelligence modes (`fully_local`, `hybrid`, `fully_external`).
- Unrestricted queue mutations are not exposed through MCP in Phase 8.1; fine-grained agent permissions (`inbox.submit`, `inbox.read`, `queue.read`, `queue.manage`) are planned for Phase 8.5.

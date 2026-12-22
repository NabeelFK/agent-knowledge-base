# Architecture

1. The Instagram importer reads local JSON and builds one record per case-sensitive shortcode. Query strings and fragments are stripped from canonical fetch URLs. Original URL strings and entries are retained in the local record.
2. SQLite stores normalized and original payloads, collection metadata, processing state, attempt counts, eligibility, and artifact locations. Reimports add evidence and memberships while retaining processing state.
3. A single processing command owns a workspace lock. It claims up to the requested limit. Interrupted work resumes the claimed attempt on the next invocation. Staging directories are private transient work areas. A completed directory is renamed into the artifacts directory before SQLite records completion. If interruption occurs between publication and the database update, the next run can adopt the published directory.
4. Caption-only mode records evidence locally. Reel media mode retrieves one video, samples the video stream, and extracts the first audio stream. Transcription uses the configured Whisper model when audio exists. Non-Reel imports produce metadata only.
5. A successful package contains `source.json`, optional `audio.wav`, optional `transcript.txt`, and for media runs `frames.json` with PNG paths under `frames/`. The frame index stores integer PTS and a rational time base for the sampled timeline, relative to the start of video. FFmpeg may select the nearest available picture for a sample. The transcript preserves original UTF-8 bytes. Downloaded video is removed with staging on ordinary completion or failure.

Attempts run sequentially. Transient network failures are retried on a later invocation after exponential backoff, with at most three attempts per queue cycle. Rate-limit responses stop the batch and set a workspace-wide minimum 15-minute cooldown. Access failures and processing errors are terminal. Use `akb status` for failure codes and `akb retry <source-id>` to start a new cycle after manual review. `akb clean` removes staging directories marked as AKB-created while no processor is active. Inspect any older unmarked staging directories manually.

Source records are snapshots of the extraction inputs. A later import can update the database record independently. Identical run settings and source media keep filenames, sampling, and the artifact schema stable. Transcription output may vary across model and FFmpeg versions or hardware.

## Local intelligence

`akb extract` takes the same workspace lock as `akb process` and selects imported SQLite records independently of their media processing state. A first model request names the caption subject and the matching topic from `intelligence.scope`. Sources outside every topic stop there as irrelevant, and very short captions go to review instead. A second request distinguishes sufficient captions, required media, uncertain relevance, and unavailable resources. A labeled caption list skips that request. If the two checks disagree, the source goes to review without retrieving media. Live retrieval requires a grounded decision for relevant Reel media. `--no-download` restricts that path to cached media.

Full-resolution FFmpeg frames remain on disk. Exact PNG duplicates share a representative while retaining each timestamp. OCR reuses one PaddleOCR engine for a frame batch. Vision sees a bounded sample if the caption indicates that visual context is needed or no OCR text was recovered. OCR and Ollama requests run sequentially.

Each `extractions/<source-id>/` directory has atomic checkpoints for routing, OCR, individual vision responses, and bounded synthesis chunks. AKB saves raw evidence before synthesis. `knowledge.json` marks a completed or irrelevant source. `review.json` holds uncertain and incomplete records. A targeted retry or `--retry-errors` can resume a matching checkpoint. A complete source reuses its snapshot unless you request `--reprocess`, which archives a differing earlier record under `history/`.

The version 2 raw evidence preserves original captions, transcript text, OCR confidences and polygons, and frame timestamps. Derived line groups retain links to their parent evidence. The transcript has no segment timestamps. `candidates.json` preserves potentially valuable excerpts outside the model's evidence budget. `knowledge.json` stores validated source-scoped statements, resource availability, and review flags. Offsets map normalized display text to its original source span. Direct visual observations retain frame IDs and review status. Long excerpts are split at list items and blank lines. A sentence that depends on the previous one carries that sentence as context. Restatements across the caption and speech are merged unless a number or negation differs. OCR text never supports a claim or recommendation directly and appears as on-screen text to verify. A separate synthesis step writes the title, overview, takeaways and ways to apply them in AKB's words. Each statement names its evidence keys, which are checked against the evidence it was given, and a statement without them is stored as AKB's suggestion. Grounding checks the source wording of the quotes. Assessing the creator's claims and the visual interpretation still requires review.

## Inbox and queue

`inbox_submissions` records what was submitted, and `processing_jobs` holds at most one active job per source and kind. `processing_attempts` keeps each try, `job_checkpoints` its finished stages with file hashes, and `job_dispatch_markers` every external request. `provider_runtime_state` caches cooldowns.

A worker claims one job with a lease and renews it from a separate connection. It checks ownership and cancellation before each stage and before anything is published. `scheduler.py` evaluates one bounded page of jobs at a time in short read transactions. The position of the next page is the sort key of the last job. It lives only in memory, so a restart begins at the front.

Knowledge is published in a fixed order: evidence file, knowledge file, stage record, search index, notes. Each file is replaced atomically. After an interruption, the stage record and the file hash decide whether only the later steps are needed. Otherwise the fingerprinted results in `extractions/<source-id>/` prevent repeated model requests.

If a request was recorded but its result was not, or a worker disappeared, `queue_service.require_source_reconciled` stops every path that could repeat the work, inside and outside the queue. [Inbox and processing queue](inbox.md) | [Recovery](recovery.md)

## Capture

`capture.py` reads versioned JSON files from one configured folder and calls the same inbox functions as the CLI. The submission ID is derived from the capture ID. Its uniqueness in `inbox_submissions` is checked in the transaction that stores the submission, so a repeated file cannot add work. A digest of the whole capture is kept with the source's history and exposes a reused ID.

A video whose caption is missing or unclear has no settled relevance. When downloads are permitted, the pipeline acquires the media first and runs the same topic check on its transcript and on-screen text, then on frame descriptions if the text stays unclear. A caption that was called sufficient but yields no grounded quote leads to the media in the same way. Without permission the result records `media_download_not_permitted`. A job that ends with `needs_review` or `incomplete` has finished, but it has not settled its source, so a later submission or the monitor's recovery can queue new work for it.

A cut JSON object cannot be parsed, and an attachment carries its checksum. AKB therefore recognizes complete files by their content and needs no waiting time. The folder is changed only after the database commit. One lock per workspace keeps two scans apart.

Files were chosen over a network receiver, because a folder needs no open port, pairing or firewall rule, and files wait there while AKB is not running. The format does not depend on the folder, so another transport can deliver the same object.

Local programs write to the capture folder. Capture from a phone or another computer uses a Telegram bot that the user creates and controls. Telegram capture is experimental and starts disabled. [Capture format and access controls](capture.md)

The owner-only `telegram.enabled` setting gates every token read and Telegram request, and the transport tests use simulated responses. `telegram_sync.py` records each page of updates and the next offset in one transaction before acknowledging it, and checks the private sender and chat. It submits links through `capture.submit`, like local capture, and puts other accepted parts on an encrypted compliance hold in the inbox. `telegram_crypto.py` encrypts held content and delivery records. `telegram_privacy.py` handles consent, deletion, expiry and purge. The monitor runs at most one Telegram pass at a time alongside local queue work. [Telegram capture](telegram.md)

Discord capture was never released and has been retired. `discord_cli.py` keeps two offline legacy commands that report leftover Discord records and remove the old Discord token entry. Schema version 8 and its tables stay so earlier workspaces upgrade without losing rows.

`credentials.py` keeps the Telegram bot token and encryption key in the store of the operating system. There is no fallback to a file.

## Knowledge management

JSON records under `extractions/` remain the source of truth for derived knowledge. SQLite adds the state that spans sources or comes from the user, and an index for lookups. `akb sync` rebuilds the derived part.

| Table | Content |
| --- | --- |
| `sources`, `collections`, `processor` | Imports, media queue and request pacing |
| `decisions` | Append-only relevance decisions. The newest one applies |
| `records` | Title, category, topic, tags, status, evidence path and note path per source |
| `resources`, `resource_references` | One row per resource, and one per source that mentions it, with evidence |
| `attachments` | Material the user obtained for a resource |
| `visuals` | Retained frames with timestamp, hash, selection and review state |
| `search_text`, `documents`, `document_facets` | Derived search index: text, entry IDs and filter values |
| `semantic_index`, `semantic_passages` | Optional: passages with their vectors, and the model that made them. They exist only after `akb index embed` |
| `search_pending`, `record_files` | Entries waiting to be indexed, and the hash of each indexed record file |
| `knowledge_collections`, `collection_members` | User collection metadata and stable source or resource links |
| `extraction_assessments` | Scope and timestamp of an automated decision made during extraction |
| `reassessment_runs`, `reassessment_items` | Scope and classifier snapshot, durable worklists and per-source outcomes |

Schema upgrades add tables, indexes and triggers. The first command that writes upgrades the file, one transaction per version, and read-only commands still open earlier versions. Earlier AKB versions refuse a newer file.

IDs are derived from stable input. A manual source uses a hash of its bytes or URL, a resource uses its canonical URL, tool name, prompt text or gated offer, and a frame uses its source and image hash. Repeating an operation therefore finds the existing row. User corrections, reviews and attachments are stored separately from detected values, so a new extraction cannot overwrite them.

Retained frames share disk space with the sampled frames and the vault through hard links where the volume allows it, and are copied otherwise. Images you import are copied into the vault, so an editor cannot alter the stored original.

Generated note content carries a hash. AKB replaces it only if the hash still matches, and leaves everything outside its markers alone.

## Search and retrieval

`retrieval.py` is the one place that answers questions about stored knowledge. Its functions take a read-only connection and return plain dictionaries with stable IDs. They do not print, write, open links or run models. The commands only parse arguments and format the result, so another interface can use the same functions.

`search.py` keeps an FTS5 index with one entry per knowledge record or resource. An import that is itself a registered resource shares one entry. The index holds selected text only. Transcripts and recognized text lines stay in the evidence files. Entry IDs are source and resource IDs, so another kind of index can refer to the same entries.

`semantic.py` adds search by meaning on top, and nothing else depends on it. The full-text update also maintains the passages of each entry, identified by a hash of their text, so removed text disappears at once and unchanged passages keep their vectors. `akb index embed` and later updates fill in missing vectors in separate batches. A search embeds the query through loopback Ollama, compares the signs of all permitted vectors, and then compares the best 2,000 exactly. If entries contain every word, both ranked lists are combined by position (reciprocal rank fusion). Otherwise close meanings come first and partial word matches follow. Vectors are only compared if the model digest, size and prompt wording are the same. `related.py` combines shared resources, tags, words and stored vectors in the same way without a model.

Collection filtering joins live, indexed membership associations during search. Collection edits need no FTS rebuild. An automated reassessment decision updates the affected source and resource facets through the existing pending-index triggers. A later successful extraction decision can supersede it. The latest manual decision always wins, and the reassessment worklist retains the earlier outcome.

The completed search scope checks the underlying record and record-file registration before applying effective relevance and collection filters. Existing semantic vectors remain available for a completed record when relevance changes. Explicit embedding fills gaps from earlier indexes. Removing a record through cleanup still removes its passages.

Triggers add an entry to `search_pending` in the same transaction as any change to a record, decision, resource, reference or attachment. The next update writes pending entries in batches, each in one transaction. Search skips pending entries, so it never presents outdated text as current. The hash in `record_files` reveals a record file that changed without the database. `akb sync` registers it.

User text never reaches FTS5 as syntax. Each word or phrase becomes a quoted string, and filter values are bound parameters. The tokenizer reduces English word endings and ignores accents. A separate column holds alternative spellings for names that it would split or shorten, such as C++, Next.js, useEffect and unspaced Chinese or Japanese text. Titles, labels and body text are scored separately with BM25 and added with fixed weights, so repetition in one group levels off.

## Storage and notes

Cleanup builds a list of files that match AKB's own names, then deletes exactly that list. It first writes `retention.json` beside the media, so missing files read as removed on purpose. Later runs then use the preserved evidence. [User guide](knowledge.md)

Obsidian renders the structured record as a categorized note with readable excerpts, dedicated literal blocks, and local evidence links. Source isolation checks can use `scripts/isolation_audit.py` to compare vault content hashes and explicitly named database files. The inventory skips symlinks, junctions and known volatile Obsidian workspace/cache paths, and reports added, removed, and modified paths.

## Configuration

`config.py` builds the typed runtime configuration from the shared schema in `config_schema.py`. Each setting defines its file representation, default, validation, override sources and impact. The loader and `ConfigurationService` use the same resolution rules for persistent and effective values. Unknown TOML fields stay in the file and outside runtime settings. The ordered scope fingerprint identifies a set of effective relevance preferences for later comparison.

`ConfigurationService` provides schema descriptions, inspection, offline validation, batch edits, resets and topic operations. It prepares an in-process change object and a structured preview before applying any change. The CLI handles argument parsing and output. A local terminal wizard can call the service, while an MCP adapter must use the gateway that authorizes calls to it.

The writer serializes the types in the schema and verifies the full edited document using `tomllib`. It replaces targeted assignments and preserves text elsewhere. Persistence uses an operating-system lock, compares the preview revision with the current file, and publishes a flushed temporary file within the same directory. Configuration commands do not open the workspace database. [Configuration reference](configuration.md)

## Modules

| Module in `src/akb/` | Responsibility |
| --- | --- |
| `cli.py`, `config_cli.py` | Command parsing and configuration output |
| `config.py`, `config_schema.py`, `config_service.py` | Supported settings, typed runtime configuration, inspection and previews |
| `config_edit.py`, `config_file.py` | Verified TOML edits and local file persistence |
| `permissions.py`, `permissions_cli.py`, `operations.py` | Owner policy, profiles, resource limits and operation inventory |
| `authorization.py`, `agent_operations.py`, `access_paths.py` | Trusted setup, centralized dispatch, approvals and filesystem boundaries |
| `inbox.py`, `inbox_cli.py`, `queue_service.py` | Submissions, staged files, job states, leases and reconciliation |
| `capture.py`, `capture_cli.py` | Capture format, folder scans and repeatable delivery into the inbox |
| `credentials.py` | Telegram bot token and encryption key in the store of the operating system |
| `telegram_api.py`, `telegram_sync.py`, `telegram_cli.py` | Gated Telegram client, durable update ledger and inbox holds, owner commands |
| `telegram_crypto.py`, `telegram_privacy.py`, `telegram_removal.py` | Encryption at rest, consent, deletion, expiry, purge and removal of what came from Telegram |
| `discord_cli.py` | Offline legacy maintenance for the retired Discord capture |
| `scheduler.py`, `queue_worker.py` | Job selection, cooldowns, execution, stage records and recovery |
| `queue_watch.py`, `watch_resources.py`, `process_control.py` | Foreground monitor, resource checks and owned child processes |
| `acquisition.py` | Automatic media acquisition for the monitor: short links resolved before a job, and earlier captures queued again once downloads are permitted |
| `queue_contracts.py`, `agent_queue.py` | One definition of each agent inbox and queue operation, and the adapters that call the owner's queue services |
| `mcp_tools.py`, `mcp_server.py` | Optional local stdio MCP server, tool schemas, and gateway dispatch |
| `skill_assets.py`, `skills/akb/` | Packaged portable agent skill (`SKILL.md`) and progressive reference guides |
| `agents.py`, `agents_cli.py` | Owner-controlled client integration planning, materialization, MCP registration, and rollback |
| `setup_service.py`, `setup_cli.py` | Reusable hardware detection, installation profiles, guided terminal onboarding wizard, noninteractive setup, and legacy note migration |
| `service.py`, `service_cli.py` | Optional user-level login startup registration (Task Scheduler, LaunchAgent, systemd user unit), pause/resume, and privacy-safe rotating status logs |
| `tray_state.py`, `tray.py` | Headless status aggregation, menu model, privacy-safe notifications, native Windows ctypes tray backend, and optional lazy-imported `pystray` backend |
| `importers/instagram.py`, `importers/tiktok.py`, `storage.py` | Export parsing (Instagram, TikTok JSON/TXT/ZIP), SQLite state, workspace lock |
| `adapters.py`, `ingestion.py`, `network_safety.py` | Shared source adapters (Instagram, TikTok, GitHub, Web), unified ingestion, deduplication, conflict-safe reconciliation, and public URL safety |
| `commands.py`, `library.py` | Knowledge commands and validated manual imports |
| `queries.py` | Reading commands, text and JSON output |
| `collections.py`, `reassessment.py`, `organization_cli.py` | Collection and reassessment services with a separate CLI adapter |
| `retrieval.py`, `search.py` | Shared retrieval functions and the full-text index |
| `semantic.py`, `related.py` | Optional search by meaning, and related knowledge |
| `records.py`, `resources.py` | Record index, relevance decisions, resource registry |
| `notes.py`, `retention.py` | Vault updates that respect edits, and bounded cleanup |
| `processing.py`, `media.py`, `models.py` | Bounded media work, subprocess safety, Whisper model verification |
| `intelligence/pipeline.py` | Routing, checkpoints, synthesis, final status |
| `intelligence/providers.py`, `providers_cli.py` | Provider-independent intelligence router, local/CLI/API adapters, external authorization, disclosure, and `akb providers` CLI |
| `intelligence/ollama.py`, `ocr.py`, `ocr_worker.py` | Loopback model client and isolated OCR process |
| `intelligence/preparation.py`, `spans.py` | Frame selection, evidence grouping, text and offset handling |
| `intelligence/candidates.py` | Literal URLs, code, commands, prompts and gates found without a model |
| `intelligence/evidence.py` | Schemas, prompts, grounding and deduplication |
| `intelligence/visuals.py` | Selection and retention of source frames |
| `intelligence/presentation.py` | Titles and Markdown rendering |

Reassessment planning, collection inspection, collection edits, deletion, and reassessment execution are distinct service entry points. The execution service owns the existing workspace lock and commits each outcome with its checkpoint after validating the input revision. Resume compares the scope and classifier settings with the saved run. The service uses the local topic classifier and bounded stored text. Future interfaces can authorize execution and eligibility changes independently from offline planning and reads.

## Design rules

- Supporting excerpts are exact spans of stored evidence. Generated summaries are stored separately with their evidence references. Prompt, code and URL artifacts come from the source material.
- AKB checks available caption evidence before acquiring media. A supported video with no caption can be acquired under explicit download permission to obtain evidence for relevance.
- On-screen text and visual observations stay separate and marked for review.
- Originals, user-written text and user decisions are never overwritten or deleted. Replaced records are archived.
- Availability, acquisition and verification are separate. Only the user can mark a resource as verified.
- The base package has no runtime dependencies. OCR runs in a separately configured interpreter.

## Agent authorization

The local stdio MCP server (`akb mcp` or `akb-mcp`) receives only `AgentGateway`. Each call checks the workspace policy, operation inventory, allowed arguments, resource limits and approval requirements before dispatch. Administration and the approval issuer stay outside MCP. Approval-dependent operations remain unavailable until a trusted client approval workflow is verified.

Schema 12 stores scoped agent requests in `agent_execution_grants`. The gateway records one job, expiry and originating policy/configuration binding. The MCP host wakes the existing local queue worker after the policy lock is released. Claim and attempt completion update the request atomically with the job. The lease fence rechecks the grant at execution boundaries. A download consumes its separate URL-bound allowance before the worker records dispatch intent. Uncertain dispatches follow the existing owner reconciliation path. The regular monitor skips reserved jobs. The owner can take over a waiting job by naming it explicitly.

Schema 13 adds `external_requests` for external AI requests that belong to no queue job. Job requests stay in `job_dispatch_markers`, and `external_usage.py` counts both tables. The daily limit is checked in the write transaction that records the request, so concurrent processes cannot exceed it. A trigger keeps the external requests of a removed job.

`storage.py` creates and upgrades the schema in one transaction under SQLite's write lock. `upgrade_backup.py` first copies an older database into the workspace's `backups` folder through SQLite's backup interface and verifies the copy. The file name comes from the contents, so a repeated attempt reuses its earlier copy.

Inbox and queue operations share their definitions in `queue_contracts.py`. These definitions supply the operation inventory, MCP tool and gateway argument checks. The adapters use the same services as the CLI. Conditions that an agent cannot override are checked in the transaction that changes the job. Scoped execution records an asynchronous request so the worker can run after the policy lock is released.

[Permissions and verification boundaries](permissions.md) | [Local MCP server](mcp.md) | [Portable agent skills](agent-skills.md) | [Agent integrations](agent-integrations.md)

# Roadmap

Agent Knowledge Base turns saved posts and your own material into searchable knowledge. Use the command line, connect an agent through MCP, or write notes to an Obsidian vault.

The first public release is v0.1.0.

## Available now

**Importing and media**
- Durable local inbox, SQLite processing queue, provider-aware scheduler, and bounded manual queue worker (`akb inbox`, `akb queue plan|run|checkpoints|reconcile`, `akb providers runtime|clear-cooldown`) with atomic file staging, deduplication, durable stage checkpoints, cooldowns, live per-dispatch authorization, stale-worker publication fencing, queued reassessment, and explicit expired-lease reconciliation (`docs/inbox.md`)
- Foreground continuous queue monitoring (`akb queue watch`) with interruptible idle waiting, local resource thresholds, optional processing windows, structured progress, and graceful shutdown
- Queue recovery: jobs behind any number of blocked ones are found, finished steps are reused after an interruption, short links keep their jobs when resolved, and work with an uncertain external outcome waits for your decision in every command
- A local capture folder for your scripts and other programs (`akb capture`), with a documented file format, repeat-safe delivery, and collection by the queue monitor (`docs/capture.md`)
- Shared source adapter and unified ingestion architecture (`akb sources adapters|detect|add|resolve|acquire|attach-images`) for Instagram, TikTok, GitHub, and public web references
- Instagram saved posts and collections from an official export, plus individual Instagram URL ingestion with automatic deduplication
- Official TikTok saved-content exports (JSON, TXT, safe ZIP; favorites separated from likes), individual TikTok URLs, short-URL reconciliation, and public TikTok video processing
- Resumable, rate-limited processing of public Reels and TikTok videos into frames, audio and transcripts, plus ordered user-supplied image attachment for carousels and slideshows
- Import of your own text, Markdown, prompts, skills, images and links

**Local and provider-independent intelligence**
- Relevance checks against topics you choose
- Speech, on-screen text and captions combined into structured knowledge
- Exact excerpts alongside generated notes, with evidence links and originals preserved
- CPU processing, with GPU acceleration for supported setups
- Provider-independent intelligence router supporting fully local (default), hybrid, and fully external (no mandatory Ollama) intelligence modes, four explicit provider support tiers (local, standard external, optional API, and supervised-only experimental CLI), independent per-operation provider and model selection, model discovery (`akb providers models`), version-bound experimental risk acknowledgement (`akb providers experimental`), explicit fallback policies, exact model provenance, and fail-closed external authorization (`akb providers`)

**Knowledge management**
- A registry of prompts, skills, repositories, tools and other resources
- Tracking of missing and gated resources, and linking of the ones you obtain
- Selected interface, code and design frames embedded in notes
- Corrections to relevance decisions, and reprocessing that keeps earlier results
- Storage policies with previewed, explicit cleanup
- User-managed collections and collection-filtered search
- Offline reassessment planning and resumable local relevance checks after interests change

**Search and retrieval**
- Full-text search across knowledge, prompts and resources
- Filters by category, tag, source, date and status
- Access to the evidence, quotes and frames behind each result
- Review of skipped, uncertain and failed sources
- Statistics and JSON output for scripts and tools

**Configuration**
- Shared TOML and CLI settings with offline validation, previews and JSON output
- Custom knowledge interests that guide future relevance decisions
- Local agent policy administration with read-only, knowledge editor and custom profiles

**Agent integration**
- Local stdio MCP server with workspace-based permissions
- Permission-filtered tool discovery, bounded structured results, and visual retrieval
- Agent access disabled by default. Sensitive configuration and collection deletion remain owner actions
- Portable, provider-neutral agent skill (`SKILL.md` with progressive reference guides) for explicit invocation and permission-aware MCP workflows
- Permission-controlled inbox and queue tools for inspection, retries, reprocessing and other job changes. Explicit grants permit one scoped local job or one authorized video acquisition attempt. The owner controls external inference, ordinary batch processing and reconciliation
- Owner-controlled client integration management (`akb agents`) for Claude Code, Codex, Gemini CLI, and Antigravity with shared workspace persistence

## Areas for future work

- Additional regional export formats and source adapters.
- Broader provider compatibility and desktop platform coverage.
- More collection views and duplicate detection improvements.
- Trusted approval workflows for additional agent operations.

## Not planned

- A separate full desktop or mobile client. AKB uses the command line, Obsidian, agents, HiveMind and the sharing features your devices already have.
- A hosted service or a required account.

## Principles

- Core features need no account, API key or paid service.
- Your data stays on your computer unless you choose otherwise.
- Claims stay linked to their source, and uncertain material is marked.
- Changing your interests never silently deletes existing knowledge.
- Imported content is never executed or treated as instructions.
- Agents use the knowledge base only when you ask them to.
- AKB owns its core workflows and works standalone without requiring Obsidian or unrelated third-party plugins.

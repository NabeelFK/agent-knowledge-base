# Roadmap

Agent Knowledge Base turns saved posts and your own material into a private, evidence-backed knowledge base that you can read in Obsidian. It stays free, local-first and usable from the command line.

The first public release, v0.1.0, is planned as a complete product, not a preview. Everything under "Planned for v0.1.0" belongs to that release. This page describes direction, not delivery dates. Features that depend on another platform are confirmed only after testing.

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
- Exact source quotes for every published statement, with originals preserved
- Optional GPU acceleration, with CPU processing supported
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
- Optional local stdio MCP server backed by the permission-checked authorization gateway
- Permission-filtered tool discovery, bounded structured results, and visual retrieval
- Default-deny policy with sensitive configuration, external access, and destructive operations withheld
- Portable, provider-neutral agent skill (`SKILL.md` with progressive reference guides) for explicit invocation and permission-aware MCP workflows
- Permission-controlled inbox submission and queue management for agents: queue plans with reasons and owner options, priorities, pause, resume, cancel, retry, reprocessing and reassessment requests, and monitor, resource and provider status. Only the owner runs jobs, authorizes external providers and settles uncertain outcomes
- Owner-controlled client integration management (`akb agents`) for Claude Code, Codex, Gemini CLI, and Antigravity with shared workspace persistence

## Planned for v0.1.0

**Semantic search**
- Optional local semantic search alongside full-text search
- A persistent search preference for current effective relevance or all completed knowledge, with a per-search override and compatible collection and explicit relevance filters across CLI, local MCP and semantic retrieval. Keep the current default until the user opts in, retain existing decisions, and keep incomplete records out of completed results.

**Agent integration**
- Trusted user approval workflows for destructive and high-impact operations, distinguishing verified human authorization from model-generated confirmation and keeping approval-dependent tools unavailable until verified per client
- Expanded authorized agent management (bounded local processing on your explicit request, export ingestion, separately authorized media downloads, resource attachment and verification, visual review, retention planning, and index maintenance) with full permission, boundary, and approval controls

**Knowledge that fits your interests**
- Expanded collection views and organization in Obsidian
- Clear handling of collection memberships whose records were removed through authorized cleanup
- More evidence-aware relevance decisions and better duplicate detection

**More sources**
- Additional regional TikTok export verification and expanded source adapters as needed

**Continuous capture**
- Optional background processing with the existing queue monitor, started manually or at user login. You choose it during setup, it needs no administrator rights, and you can inspect, stop or remove it at any time without losing knowledge
- Optional capture from your phone and other computers through a Telegram bot that you create and control. Available as an experimental, owner-activated feature that is off by default. Links become sources queued for processing; text and files you send directly stay on hold. Wider testing on real devices continues, and questions about Telegram's developer rules remain open. Telegram keeps unread items for up to 24 hours while your computer is off. AKB runs no server, and everything else works without a Telegram account
- Sharing from iPhone, Android and desktop through Telegram's own share and message features, which still needs testing on real devices. An iPhone Shortcut remains optional
- Capture from a desktop browser
- A command that shows and, after your confirmation, removes what came from Telegram, without touching notes you edited or sources you also added in another way
- Automatic download and local processing of the videos you capture, after you allow it once

**Choice of intelligence provider**
- Live verification of additional authenticated CLI providers as upstream inference-only isolation controls mature
- Optional external provider consent refinements alongside trusted user approvals

**Setup and documentation**
- A guided terminal wizard for installation and preferences
- Reuse of the CLI and TOML settings through the wizard and authorized agent operations
- Core, CPU, NVIDIA GPU and custom installation profiles
- Guides for Windows, macOS and Linux, plus example workflows
- Optional third-party application integration demonstrating AKB as an independent, reusable local knowledge backend (without requiring any third-party app or GUI)

## Not planned

- A custom desktop or mobile app. AKB uses the command line, Obsidian, agents and the sharing features your devices already have.
- A hosted service or a required account.

## Principles

- Core features need no account, API key or paid service.
- Your data stays on your computer unless you choose otherwise.
- Claims stay linked to their source, and uncertain material is marked.
- Changing your interests never silently deletes existing knowledge.
- Imported content is never executed or treated as instructions.
- Agents use the knowledge base only when you ask them to.
- AKB owns its core workflows and works standalone without requiring Obsidian or unrelated third-party plugins.

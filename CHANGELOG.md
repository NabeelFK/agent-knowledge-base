# Changelog

## v0.1.2

Reliability corrections for imported videos and external AI providers.

**Before you upgrade:** the database moves from schema 12 to 13 the first time AKB writes to it. Earlier versions cannot open it afterwards. AKB saves a verified copy first, and [going back](docs/migration.md#return-to-an-earlier-version) means restoring that copy.

- Complete image analysis with Claude and other external providers, and reuse their saved answers.
- Recognize Instagram posts imported by earlier versions, so that reels without a caption can use their video, as TikTok videos can. No new import is needed.
- Judge a video with a missing, short or vague caption by its speech, on-screen text and frames when downloads are permitted. Add `akb queue add` to queue such imports by collection without marking them relevant.
- Require quotable evidence for a finished record. Takeaways that a model wrote no longer complete one, and those without support in the cited evidence become labelled suggestions.
- Apply the daily external request allowance to manual commands as well as background processing.
- Accept narrated lists and numbered on-screen lists as evidence, so that a checklist video can become a finished note. The words must match the source.
- Name the provider and model that described a frame. Existing notes are corrected by `akb sync --write-note` without another request.
- Title each still by what its own frame shows, or keep the title general. Unrelated interface text and creator names are no longer used.
- Look up frame descriptions, frames and retained stills with `akb evidence --ref`, and explain a reference that selects nothing.
- Mark each result with a `knowledge_state`, so that agents can tell finished knowledge from captions and unfinished sources.
- Check a Claude Code registration when its settings file is larger than 256 KiB. AKB still changes only files below that size.
- Tell agents, under the two proactive consultation policies, that AKB holds general knowledge and that a task need not name a project. Run `akb agents sync --yes` to update connected agents.
- Allow a daily external request allowance of up to 5,000. The default stays 50.
- End a provider hold that waited for the owner with `akb providers clear-cooldown`.
- Let a job continue the next day when the daily allowance ends between two of its requests.
- Save a verified copy of the database in the workspace's `backups` folder before an upgrade changes its format, and stop if that fails. The upgrade is now a single transaction, so an interruption leaves the earlier database.

Known limitations:

- The evidence check compares the wording of a takeaway with its cited source. It can miss a subtle error, and it is skipped for sources that are not in English.
- The daily allowance keeps its setting name, `providers.unattended_max_requests_per_day`, although it now covers manual commands too.

## v0.1.1

Focused update adding owner-configurable knowledge consultation policies for connected AI agents.

- Add `agents.consultation_policy` with three modes: `explicit` (default), `context_aware`, and `always`. Existing configurations and new installations default to `explicit`.
- Add the consultation policy setting to Windows Setup, the terminal setup wizard (`akb setup`), and CLI configuration (`akb config set agents.consultation_policy ...`).
- Propagate consultation policy changes consistently across managed client skills (`SKILL.md`, Claude Code frontmatter, Codex `agents/openai.yaml`) and local MCP server instructions via Setup save or `akb agents sync --yes`, without overwriting unrelated user skills or configuration.
- Preserve all existing MCP permission boundaries, workspace restrictions, opt-out precedence, and v0.1.0 installation compatibility.

## v0.1.0

First official release of AKB, a personal knowledge base for AI agents.

- Import saved Instagram and TikTok links, add local material, and capture new items through a browser or an optional Telegram bot.
- Process selected media locally or use explicitly authorized external and hybrid AI routes.
- Publish editable Markdown notes with source citations and chronological stills in Obsidian.
- Search by keyword, local embeddings or both. Connect agents through permission-controlled MCP tools.
- Set up background processing through the Windows installer or the terminal. Use the optional HiveMind integration on Windows.

This early release includes an unsigned Windows x64 installer. See [installation and platform support](docs/installation.md) and [security guidance](SECURITY.md).

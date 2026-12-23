# Changelog

## v0.1.3

An update manager, clearer connection status and better organized resources.

Reliability of media processing.

- Keep a saved AI answer recorded as received when a later download, frame extraction or transcription fails. Such a failure no longer blocks the job for reconciliation or counts toward the hourly provider failure limit, and a retry uses the saved answer again.
- Say why a download or video failed when yt-dlp or FFmpeg gave a reason AKB knows, without storing the tool's own output.
- Recognize private TikTok posts, posts for followers only and posts without a video. They finish with a flag instead of a general download error.
- Do not use up a job's attempts while it only waits for the shared download pause.
- Extract frames from a video that names a reserved color value, which FFmpeg 9 refuses. AKB tries the normal way first, then once more with only that value marked unknown, and records that it did. The picture stays the same.

Resources and vault.

- Recognize singular and plural wording for prompts, skills, templates, repositories and MCP servers, and no longer mistake general uses such as "design skills" or "MCP client" for a resource.
- Add `akb resources reclassify`, which applies better rules to stored resources without AI and keeps their IDs, sources and history, and `akb resources unverified` for repository links that were only read from the screen.
- Give linked repositories and material that AKB really holds their own vault notes. Gated resources get none.
- Let permitted agents read the text of a held resource through `akb_get_resource` with `content: true`.

Connection state and Telegram.

- Show whether Telegram really answers and when it last did, apart from the running monitor, the internet connection and the AI providers. A silent monitor is shown as not responding.
- Reconnect within about a minute after an outage. The pause between attempts could grow to an hour before.
- Hold jobs that need the network during an outage. A confirmed outage never uses up a source's attempts, however long it lasts.
- Say in a receipt that a message was delayed by an outage, and tell the owner once when a longer outage is over.
- Do not repeat a Telegram receipt that may already have arrived, and send one later that certainly never left the computer.
- Show the tray icon in green only when no configured service has a known problem. A failed job that a later one resolved no longer counts.

Windows installer.

- The `akb.exe`, `akb-mcp.exe` and `akb-tray.exe` files in the installation use the included Python. Before, they looked for the Python of the build computer and could not start.

Updates.

- Check the official repository for new stable releases from the tray, AKB Setup and `akb update`. With the Windows installer, AKB can download and verify the installer and open it after you confirm. Turn automatic checks off with `updates.automatic`.
- The Windows installer changes nothing while AKB still runs from its folder, and names the program. Before, it could leave old files behind that blocked the next installation.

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

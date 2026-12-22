# Changelog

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

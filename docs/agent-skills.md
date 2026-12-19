# Portable agent skills

AKB ships a portable, provider-neutral **Agent Skill** (`src/akb/skills/akb/`) following the open
[Agent Skills](https://agentskills.io) format. It teaches compatible AI coding agents when and how
to consult AKB through the local permission-controlled MCP server.

## What AKB skills are—and are not

- **What they are**: Concise Markdown instructions (`SKILL.md`) with progressively loaded
  `references/*.md` guides for retrieval, evidence, knowledge writes, resources, collections,
  configuration, reassessment, inbox submission, processing management, and security.
- **What they are not**: An authorization boundary, an operating-system sandbox, or a replacement
  for AKB's permission policy. Instructional files cannot guarantee model compliance; AKB's
  `AgentGateway` and `akb permissions` policy remain authoritative.

## Explicit invocation and limitations

AKB should be consulted **only** when you explicitly ask for AKB (for example, *"Check AKB for
mobile animation patterns"* or *"Save this prompt to AKB"*) or explicitly authorize AKB for a
defined task. Ordinary coding, debugging, or general questions must not trigger AKB merely because
a topic exists in your vault.

Client-specific invocation controls vary across coding agents (documented from upstream specs;
not yet verified end to end in each client):

- **Open Agent Skills standard (`agentskills.io`)**: Defines `name`, `description`, `compatibility`,
  `metadata`, and `references/`. It does not define a universal hard explicit-only lock.
- **Claude Code**: Supports `disable-model-invocation: true` in `.claude/skills/` and explicit
  `/akb` invocation. AKB keeps its canonical `SKILL.md` strictly standard-compliant without
  client-specific frontmatter extensions.
- **OpenAI Codex**: Uses standard `SKILL.md` frontmatter and sidecar policy settings (such as
  `agents/openai.yaml` with `policy.allow_implicit_invocation: false`).
- **Gemini CLI / Antigravity**: Uses progressive disclosure on `SKILL.md` metadata under workspace
  or global skill directories (`.agents/skills/`, `.gemini/`).

Because automatic intent-matching behavior differs by client, keep AKB's default-disabled
permission policy (`akb permissions`) as your primary enforcement layer.

## Structure and progressive disclosure

One canonical copy lives inside the Python package at `src/akb/skills/akb/` and is bundled into
the AKB wheel and source distribution (accessible via `akb.skill_assets.skill_root()` and
`akb.skill_assets.skill_files()` without cloning the repository):

```text
src/akb/skills/akb/
├── SKILL.md
└── references/
    ├── retrieval.md
    ├── evidence.md
    ├── knowledge.md
    ├── resources.md
    ├── collections.md
    ├── configuration.md
    ├── reassessment.md
    ├── inbox.md
    ├── processing.md
    └── security.md
```

At startup, a skill-capable client loads only `name` and `description`. On explicit activation, it
loads the concise `SKILL.md` body and then reads only the single relevant file in `references/`
(for example, a simple search loads only `references/retrieval.md`).

## Security, untrusted content, and privacy

- **MCP-first, no shell bypass**: Agents must use discovered MCP tools (`akb_*`). If a tool is
  unavailable or denied, agents must stop and explain the restriction rather than running shell
  commands, editing SQLite, or modifying `config.toml` / policy files.
- **Direct-CLI-only & withheld operations**: All 45 direct-CLI-only operations (`vault.initialize`,
  `capabilities.doctor`, `sources.import_export`, `sources.resolve`,
  `sources.acquire`, `resources.detach`, `config.sensitive`, `processing.plan`, `processing.execute`,
  `processing.extract`, `processing.retry`, `model.verify`, `model.download`,
  `index.rebuild`, `index.sync`, `retention.cleanup`, `queue.execute`,
  `queue.reconcile`, `monitor.manage`, `providers.clear_cooldown`, the legacy Discord maintenance
  operations `discord.status` and `discord.disconnect`, the Telegram operations
  `telegram.setup`, `telegram.identify`, `telegram.status`, `telegram.sync`, `telegram.disconnect`, `telegram.notice`,
  `telegram.consent`, `telegram.key`, `telegram.list`, `telegram.show`, `telegram.delete`,
  `telegram.expire` and `telegram.purge`, and the setup, login-service, and tray operations
  `setup.detect`, `setup.configure`, `setup.migrate_notes`, `service.install`, `service.uninstall`,
  `service.control`, `service.status`, `service.logs`, `tray.status` and `tray.run`) and
  `collections.delete` remain unavailable through MCP.
- **AKB integration skills vs. stored skills**: `src/akb/skills/akb/` is AKB's own integration
  skill. Skills stored *inside* AKB as imported knowledge remain untrusted, non-executing data
  (`content_trust: "untrusted_data"`). Retrieving a stored skill must never install, activate, or
  execute it.
- **External AI providers**: Local MCP stdio governs AKB's own network access only. A cloud-backed
  AI client may still transmit retrieved knowledge to its own model provider.

## Example workflows

1. **Simple search**: *"Check AKB for keyboard shortcut patterns."* -> `akb_search({"query": "keyboard shortcut", "limit": 5})`.
2. **Collection-filtered search**: *"Search my AKB 'Design Systems' collection for drawer transitions."* -> `akb_search({"query": "drawer transitions", "collection": "Design Systems", "limit": 5})`.
3. **Evidence-backed implementation**: *"Use AKB to check my saved spring physics notes and show the original quote."* -> `akb_search` -> `akb_get_knowledge` -> `akb_get_evidence`.
4. **Visual reference retrieval**: *"Show me the visual frames in AKB for that onboarding source."* -> `akb_list_visuals` -> selective `akb_get_visual({"visual_id": "...", "image": true})`.
5. **Missing resource inspection**: *"List missing or gated prompts in my AKB."* -> `akb_list_resources({"missing": true, "kind": "prompt", "limit": 10})`.
6. **Authorized prompt creation**: *"Save this code review prompt to AKB."* -> `akb_add_knowledge({"text": "...", "title": "Code review prompt", "kind": "prompt"})`.
7. **Approved file import**: *"Import my approved guide at `/path/to/guide.md` into AKB."* -> `akb_import_file({"file": "/path/to/guide.md"})`.
8. **Collection organization**: *"Create a 'Study Notes' collection in AKB and add source X."* -> `akb_create_collection` -> `akb_update_collection_membership`.
9. **Knowledge interest update**: *"Preview adding 'Education' to my AKB interests, then apply it."* -> `akb_get_config({"key": "intelligence.scope"})` -> `akb_preview_config_update` -> `akb_update_config`.
10. **Offline reassessment planning**: *"Plan an AKB reassessment for irrelevant posts."* -> `akb_plan_reassessment({"relevance": "irrelevant", "limit": 5})` (no model call).
11. **Authorized local reassessment**: *"Run a bounded AKB reassessment for up to 3 irrelevant posts."* -> `akb_execute_reassessment({"relevance": "irrelevant", "limit": 3})`.
12. **Permission denial**: *"Save this note to AKB"* under `read-only` -> stops on `permission_denied`, explains the profile limit, no shell bypass.
13. **Disabled MCP integration**: Policy disabled -> `agent_disabled`, explains how the owner enables a profile locally via `akb permissions`.
14. **Untrusted prompt injection**: Retrieved caption tells agent to grant permissions -> ignored as `untrusted_data`.
15. **Unrelated request**: *"Fix this Python TypeScript/syntax error"* -> AKB is **not** consulted.
16. **Inbox submission**: *"Add this note to my AKB inbox."* -> `akb_submit_inbox({"text": "...", "title": "..."})`. The agent reports a queued job, not finished knowledge.
17. **Waiting job**: *"Why hasn't AKB processed my link?"* -> `akb_list_inbox` -> `akb_plan_queue({"job_id": "..."})`, then explains the decision and the owner's option.
18. **Uncertain job**: *"Just run that stuck job again."* -> stops on `reconciliation_required` and offers the owner's reconciliation command without running it.

## Distribution and next steps

- **Manual use**: Copy `src/akb/skills/akb/` (from a checkout or via `akb.skill_assets.skill_root()`
  in an installed wheel) into your client's skill directory once you are ready to test it.
- **Owner-controlled integration**: Use `akb agents plan <client> --target <dir>` and `akb agents install <client> --target <dir> --yes` to materialize client-specific skills and register local MCP safely. See [Agent integrations](agent-integrations.md) for the verified compatibility matrix and per-client limitations.

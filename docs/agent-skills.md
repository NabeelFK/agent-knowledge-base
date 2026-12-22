# Portable agent skills

AKB includes an [Agent Skills](https://agentskills.io) package at `src/akb/skills/akb/`. It gives
compatible clients instructions for using the local MCP server.

## Instructions and permissions

The skill combines `SKILL.md` with task guides in `references/`. The gateway applies the workspace policy to each MCP request. A client with its own shell or filesystem access still has the operating system user's privileges. [Agent permissions](permissions.md)

## Consultation policy and invocation controls

By default (`agents.consultation_policy = "explicit"`), AKB should be consulted **only** when you
explicitly ask for AKB (for example, *"Check AKB for mobile animation patterns"* or *"Save this
prompt to AKB"*) or explicitly authorize AKB for a defined task. Ordinary coding, debugging, or
general questions must not trigger AKB merely because a topic exists in your vault.

You can also choose `context_aware` or `always` in AKB Setup or via `akb config set
agents.consultation_policy <mode>` followed by `akb agents sync --yes`. Proactive modes encourage
read-only retrieval of existing knowledge only, never grant extra permissions, and are always
overridden by an explicit user instruction not to consult AKB. They tell the agent that AKB holds
reusable general knowledge, so a request for design, coding, architecture, planning, prompting or AI
tooling can qualify even when it names no project. AKB complements other skills, repository
instructions, official documentation and web research. Tool selection remains dependent on
the agent and its harness; AKB does not guarantee that every client will automatically consult AKB
on every relevant task.

Client-specific invocation controls vary across coding agents:

- **Open Agent Skills standard (`agentskills.io`)**: Defines `name`, `description`, `compatibility`,
  `metadata`, and `references/`. It does not define a universal hard explicit-only lock.
- **Claude Code**: Supports `disable-model-invocation: true` in `.claude/skills/` and explicit
  `/akb` invocation. Under `explicit`, AKB injects `disable-model-invocation: true` when
  materializing the skill; under `context_aware` and `always`, AKB omits that lock and renders the
  selected consultation policy into `SKILL.md`. Canonical `SKILL.md` remains standard-compliant.
- **OpenAI Codex**: Uses standard `SKILL.md` frontmatter and sidecar policy settings
  (`agents/openai.yaml`). AKB sets `policy.allow_implicit_invocation: false` under `explicit` and
  `true` under `context_aware` and `always`.
- **Gemini CLI / Antigravity**: Uses progressive disclosure on `SKILL.md` metadata under workspace
  or global skill directories (`.agents/skills/`, `.gemini/`).

Because automatic intent-matching behavior differs by client, keep AKB's permission policy
(`akb permissions`, disabled by default) as your primary enforcement layer. Restart active agent
sessions after changing the consultation policy so updated skill files and MCP instructions take
effect.

## Packaged files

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

Clients decide when to load skill metadata and instructions. The AKB skill directs the client to
load only the references needed for your request. For instance, search starts with `references/retrieval.md`.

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
15. **Unrelated request**: *"Fix this Python syntax error."* No AKB call is needed.
16. **Inbox submission**: *"Add this note to my AKB inbox."* -> `akb_submit_inbox({"text": "...", "title": "..."})`. The agent reports a queued job, not finished knowledge.
17. **Waiting job**: *"Why hasn't AKB processed my link?"* -> `akb_list_inbox` -> `akb_plan_queue({"job_id": "..."})`, then explains the decision and the owner's option.
18. **Uncertain job**: *"Just run that stuck job again."* -> stops on `reconciliation_required` and offers the owner's reconciliation command without running it.

## Install the skill

- **Manual use**: Copy `src/akb/skills/akb/` (from a checkout or via `akb.skill_assets.skill_root()`
  in an installed wheel) into your client's skill directory once you are ready to test it.
- Use `akb agents plan <client> --target <absolute-project-dir>` to preview the files and
  `akb agents install <client> --target <absolute-project-dir> --yes` to install the skill and
  register the MCP server. See [client installation and test coverage](agent-integrations.md).

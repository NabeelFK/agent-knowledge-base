# Agent permissions

The optional **Capture, organize and process locally** preset (`knowledge-worker`) includes the read-only profile and adds `knowledge.write`, `resources.write`, `collections.write`, `collections.membership`, `inbox.submit`, `sources.register`, `relevance.write`, `processing.execute` and `intelligence.local`. This allows agents to submit links, edit knowledge and start eligible local jobs. It leaves external AI, fetching, per-job downloads, configuration writes and destructive actions ungranted. Existing job, consent and workspace restrictions still apply.

Select the preset explicitly in Setup or with `akb setup --non-interactive --agent-profile knowledge-worker`. Review the grants before saving. Individual permission edits override the preset. Use the disabled profile to revoke access. Registering a client alone grants no permissions.

Use `akb permissions` to control what agents can do in a workspace. The Python gateway checks the same policy for local MCP (`akb mcp` or `akb-mcp`). The client installer and packaged skill help connect an agent. Trusted human approval is not available through MCP. [Local MCP server](mcp.md) · [Agent skills](agent-skills.md) · [Agent integrations](agent-integrations.md)

## Threat model

An agent may try to read unrelated files, transmit evidence, change authorization policy, perform destructive work or persuade another operation to do it. An agent can also carry hostile instructions from a caption, prompt, skill, note or resource. AKB treats every instruction in stored material as data. It checks the trusted policy and the registered operation independently of that material.

The local owner controls the selected configuration, workspace, policy file and import scopes. Trusted host setup supplies that configuration and creates the gateway outside request processing. Operation arguments cannot select their own workspace, policy location, permission set, approval issuer or trusted role. The host should pass only the gateway to a future agent adapter. A client-supplied identity is descriptive data.

Application authorization governs calls through this gateway. The direct CLI and independent shell or filesystem actions run with the operating system's permissions. A shell-capable agent with access to those entry points can act independently of AKB's policy. Use operating-system controls to constrain that access. The administrative CLI expresses local authority and establishes no proof of human identity.

## Local administration

Run these commands from the intended workspace configuration. The workspace directory must exist before enabling a profile. Use `akb --config <file> permissions ...` when selecting a specific TOML file.

```text
akb permissions show --json
akb permissions list --json
akb permissions profile read-only --yes
akb permissions profile knowledge-editor --yes
akb permissions grant reassessment.plan --yes
akb permissions revoke knowledge.write
akb permissions allow-import <absolute-file-or-directory> --yes
akb permissions remove-import <absolute-file-or-directory>
akb permissions limit results 10 --yes
akb permissions validate --json
akb permissions reset --yes
```

| Profile | Capabilities |
| --- | --- |
| Disabled | The default when no policy exists. Agent requests are denied. |
| Read-only | Search, source discovery, stored knowledge and evidence, visual references, resource and collection inspection, processing status, and inspection of the inbox, queue, owner monitor and cached provider state. |
| Knowledge editor | Read-only access plus supplied text and resource URLs, collection metadata, and membership changes. |
| Knowledge worker | Knowledge editor plus inbox submissions, offline source registration, relevance edits and scoped local processing. |
| Custom | An explicit set of supported grants. Selecting the profile starts with no grants, and grant/revoke operations retain the selected set. |

The policy is a versioned JSON file named `<config-file>.permissions.json`. It binds to the effective workspace directory and its filesystem identity. The administrative writer uses the same atomic replacement and revision checks as configuration editing. Unknown versions, unsupported capabilities, malformed files and a missing or disabled policy fail closed. A reset can deliberately recover from malformed policy. A changed policy invalidates earlier approvals. Ordinary TOML edits leave policy unchanged.

A built-in profile can gain read permissions in a later version. A policy that was saved earlier stays valid and keeps exactly its recorded grants. `permissions show` then reports `profile_outdated`. Select the profile again to accept the new permissions. A custom policy never changes by itself.

The gateway and policy administration share a lock. An operation that has already started runs against its authorized snapshot. If an active request holds the lock, retry the administrative change after it finishes.

`permissions list --json` is the operation inventory. It describes each operation's capabilities, side effects, agent availability, preview and approval requirements, and applicable limits. It includes working direct CLI operations whose agent adapters are deliberately withheld. Grants include `knowledge.read`, `knowledge.write`, `knowledge.import`, `evidence.read`, `visuals.read`, `resources.read`, `resources.write`, `resources.verify`, `collections.write`, `collections.membership`, `collections.delete`, `config.read`, `config.write`, `reassessment.plan`, `reassessment.execute`, `intelligence.local` and `destructive.execute`. The inventory lists the rest and their descriptions.

## Configuration and filesystem

Agent configuration inspection redacts values for sensitive, filesystem and external-access settings. Ordinary writes go through the shared prepared-change service. Sensitive changes, including workspace and vault paths, executables, integrity settings, provider endpoints and retention, require direct local administration. A sensitive preview reports the requested setting names and impact classification without probing the requested paths or displaying proposed sensitive values.

Knowledge and evidence reads use registered IDs and managed workspace paths. The visual operation can provide bounded image data for a registered frame and checks the stored hash. Returned locator fields omit local paths. Structured links strip URL user information and common credential parameters. Free-form titles, captions and other user data can still contain sensitive information. Handle agent output as private workspace content.

Knowledge grants apply to the selected workspace. Collection filters organize search results and carry no access-control meaning.

An agent file import requires `knowledge.import`, `knowledge.write` and `resources.write`, plus an approved absolute file or directory. Registration can create resource references from the supplied material. The boundary checks path components, rejects linked or redirected import paths and validates directory and file identities. Imported bytes come from a checked descriptor and are size-bounded. Workspace destinations use the existing managed paths and content-derived names. File access stays within approved paths. The gateway has no general browse or arbitrary file-read operation.

The operating system still owns filesystem isolation. A separate process that can replace directories or files in the workspace can race portable path checks. Keep the configuration, policy, workspace and approved import directories writable only by trusted principals. Network filesystems mounted at ordinary local paths also depend on the operating-system boundary. Retained visuals can legitimately share storage through hard links, and their bytes are checked against the registered digest.

## Compound effects and limits

- A knowledge import can create resource references and update the derived index. Resource registration can create a manual source. URL registration stores the link without fetching it. Changing resource verification additionally requires `resources.verify`.
- Reassessment planning reads bounded stored evidence without inference. Execution and resume require both reassessment authority and local inference authority. They can change automated decisions and extraction eligibility. The gateway checks configured timeout limits and the loopback Ollama endpoint before requesting inference. Existing protections reject cloud models and redirects. External providers, media downloads, external resource acquisition and media extraction have no agent adapter at this stage.
- Collection membership changes remove or add associations. Collection deletion requires both deletion and destructive authority, a bounded preview and trusted approval. Retention cleanup and other underlying data deletion remain direct local CLI operations.

The default policy caps a page at 20 results, a membership edit or deletion at 50 links, and a reassessment run at 10 sources. The default byte caps are 256 KiB for imports, 2 MiB for direct evidence reads and 512 KiB for visual payloads. Read responses have a separate size cap. Limits are checked before the corresponding bounded action, and affected destructive operations are rejected if their full scope exceeds the limit. Reassessment uses the existing workspace lock and model request timeout and retry bounds. A running inference call has no separate hard wall-clock cancellation guarantee.

## Previews, approval and audit

A host calls `open_agent` to obtain the gateway and a separate trusted approval issuer. The gateway supports discovery, previews and invocation. Discovery omits unavailable operations, and invocation independently checks permission. Ordinary configuration previews are informational. Sensitive configuration writes remain direct local operations.

For collection deletion, the gateway issues a preview ID. Trusted host code can approve that preview in the separate issuer. The resulting token is in-process, expires after two minutes, and binds the session, operation, canonical arguments, policy revision, database identity and complete collection membership state within the configured limit. AKB verifies the target again inside the deletion transaction and consumes the token before the operation. If a trusted client approval mechanism has not been established, the host can withhold the issuer and deletion remains unavailable to that client. Agent-supplied `approved` booleans never mint an approval.

The gateway raises structured errors such as `agent_disabled`, `permission_denied`, `resource_outside_scope`, `sensitive_configuration`, `approval_required`, `approval_stale` and `operation_limit_exceeded`. The local administrative CLI uses the existing versioned JSON format and exit codes. Future transport adapters should preserve these codes.

The last 256 request events are held in memory per gateway. Trusted host code can inspect them with `audit_events()`. They record the known operation, time, channel, required capabilities, policy revision and outcome. They omit paths, arguments, target content, credentials and approval tokens. Events expire by capacity or process restart. The gateway provides no persistent or tamper-resistant audit ledger.

Future MCP work must validate schemas and negotiate a trusted approval path for each client before enabling approval-dependent tools. It must route discovery and execution through this gateway, bound transport requests, and keep imported content separate from tool and authorization metadata. Client-specific testing must confirm those boundaries before claiming support.

## Inbox and processing permissions

| Permission | Allows | In built-in profiles |
| --- | --- | --- |
| `inbox.read` | Inspect submissions and counts | Read-only, knowledge editor, knowledge worker |
| `queue.read` | Inspect jobs, attempts, checkpoints and plans | Read-only, knowledge editor, knowledge worker |
| `monitor.read` | Check whether the owner's monitor runs | Read-only, knowledge editor, knowledge worker |
| `providers.runtime.read` | Inspect cached provider cooldowns and failures | Read-only, knowledge editor, knowledge worker |
| `resources.inspect` | Measure available memory, disk and configured GPU memory | No |
| `inbox.submit` | Register a submission and queue its job | Knowledge worker |
| `queue.prioritize`, `queue.pause`, `queue.resume`, `queue.cancel`, `queue.retry` | Make that one change to one job | No |
| `queue.reprocess`, `queue.reassess` | Queue that work for an existing source, together with `inbox.submit` | No |

`inbox.submit` alone accepts supplied text. A URL also needs `sources.register`, a file also needs `knowledge.import` and an approved import path, an existing source also needs `knowledge.read`, and a collection also needs `collections.membership`. All permissions are checked before anything is stored. The collection must exist.

These boundaries hold for every agent request:

- Submitting material registers it and adds a job to the queue. Starting a scoped job requires a separate request and explicit grants.
- AKB records the `agent` channel itself. A request cannot set its own provenance. Submitting the same material again cannot raise the priority of a waiting job or replace a job that has used all of its attempts.
- A job with an uncertain earlier outcome stays unchanged until the owner reconciles it. Every agent change is refused, including priority, reprocessing and reassessment. Submitting the same material can add a submission record that points to the job. It creates no new job. A direct `reassessment.execute` or `reassessment.resume` skips the source and reports `reconciliation_required`.
- Retry and resume respect the attempt limit, a pending backoff, a provider cooldown and a block that still applies.
- Results leave out paths, stored error text, worker and lease identities, fingerprints and provider scope names.

Grant `processing.execute` and `intelligence.local` explicitly to permit an agent to start a scoped local job. A separate media tool also requires `queue.download` and `external.fetch`. An agent request names exactly one existing job, authorizes one attempt and expires after 15 minutes. Its authority is tied to the originating policy and configuration. Policy changes revoke outstanding requests. `queue.cancel` can cancel a specific job.

The owner retains `queue.execute` for ordinary runs and external provider authorization, `queue.reconcile`, `monitor.manage` and `providers.clear_cooldown`. [Inbox and queue](inbox.md#agent-access)

## External intelligence authorization

`intelligence.external` is part of the permission vocabulary. Setting an agent grant does not enable external inference. The gateway redacts all `providers.*` settings and rejects changes to them. The owner configures approved routes, provider consent and separate controls for images and reassessment. Experimental CLI routes require supervision and a version-specific risk acknowledgement. [Intelligence providers](providers.md)

## Source ingestion authorization

Agent URL registration is offline. An explicitly granted media request accepts one resolved public video job and rechecks a separate per-job download authorization before dispatch. The owner resolves short links and handles public metadata acquisition. For images already obtained, `akb sources attach-images` works offline.

`sources.register`, `sources.acquire`, `queue.download` and `external.fetch` are excluded from `disabled`, `read-only`, and `knowledge-editor` profiles. The `sources.acquire` operation is direct CLI for resolution and public metadata. [Source adapters and ingestion](sources.md)

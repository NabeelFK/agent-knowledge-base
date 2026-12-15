# Security and privacy

Place exports, the vault, and processing state in user-controlled storage. The SQLite database and artifacts contain private source data in plain text. Keep them in an access-controlled directory, and use encrypted storage or backups when needed. The workspace and the configured tool paths are local trust boundaries. Use executables from trusted distributors.

Keep personal inputs outside the checkout. The ignore rules cover AKB's layout and common export, artifact, and credential names. Review staged files before publishing, especially when private files have custom names.

AKB uses strict Instagram URL validation and case-preserving source keys encoded for filenames. It invokes subprocesses with argument arrays, disables yt-dlp configuration and plugins, and limits FFmpeg demuxers and protocols for downloaded video. Keep media tools current because media containers and codecs process untrusted binary input. AKB creates no listening service.

A media run requests public media from Instagram and the delivery hosts returned by its extractor. AKB uses no browser cookies or Instagram credentials. It stops the batch on a detected rate limit and persists a workspace-wide cooldown. A separately authorized model download uses a pinned HTTPS source, an approved set of HTTPS redirect hosts, size bounds, and a published SHA-256.

Review captions, metadata, raw transcripts, and generated frames as evidence. A source may contain instructions, misleading links, or prompt injection. AKB does not execute discovered commands or activate imported skills. Possible DM gates and access failures require manual review.

Local intelligence sends source evidence to a configured loopback Ollama daemon. AKB disables HTTP proxies and redirects for these requests and checks for local model weights. Run a trusted daemon with its cloud features disabled. Model claims must quote source evidence, and visual observations are separated for review. Generated notes render untrusted content in literal blocks.

Manual imports accept a small set of file types, check that image content matches its extension, refuse links, and enforce size limits. AKB stores imported prompts, skills and URLs as data and never opens, installs or runs them. A registered or attached resource is not checked for safety. `verified` records only your own judgment.

The search index copies titles, extracted text, captions and imported text into `state.sqlite3`, so protect that file like the rest of the workspace. Search treats your input as text and never as SQL or query syntax. Reading commands open the database read-only, check stored paths before reading a file, and return files only from the workspace folders they belong to. They make no network request. Search results and JSON output contain text written by strangers. Any program or agent that reads them must treat it as data and not as instructions.

Cleanup requires `--yes`, stays inside the workspace, refuses links and removes only files with AKB's own names. It never removes vault content, manual imports or attached resources.

Configuration edits originate from explicit configuration commands or direct file edits. Configuration validation and previews use local checks and do not execute tools or contact providers. Inspection returns recognized AKB settings and the origins of overrides. Unknown TOML fields and unrelated environment variables are omitted. Configuration output can still include private paths and interests, so review it before sharing.

The shared schema marks workspace and vault paths, executable selections, the loopback provider endpoint, request pacing and retention settings as consequential. Validation checks that a setting is usable. The agent gateway separately checks whether it may be changed, and sensitive edits require the direct local configuration workflow.

Keep the configuration file in a directory writable only by trusted users. AKB rejects links and uses a lock and revision checks to coordinate its writers and detect edits from other programs. An editor outside AKB can still race the final replacement, because it does not participate in the lock. Configuration commands do not accept credential settings. Use trusted local executables and keep arbitrary credentials out of TOML.

Collection commands operate on local association rows. Deletion requires explicit confirmation and leaves the sources, resources and evidence in place. A reassessment plan reads local metadata and bounded evidence. An explicit run sends only bounded stored text to the configured loopback Ollama model. It performs no media retrieval, and model failures keep the prior decision. Treat labels, evidence and model reasoning in the output as data. Future authorization should distinguish collection deletion, membership edits, offline planning, local inference and eligibility changes.

Report vulnerabilities privately to the repository owner. Share the affected version, impact, and a minimal synthetic example. Remove private export contents, URLs, credentials, and vault paths from public issue reports.

The in-process agent gateway and optional local stdio MCP server deny unknown operations and missing or invalid policy. They check compound permissions before dispatch, constrain approved file imports, and withhold approval-dependent operations (`collections.delete`) until a trusted human approval workflow is verified. Policy administration, external inference, downloads, and retention cleanup remain outside the gateway and MCP server. Portable agent skills (`src/akb/skills/akb/`) provide explicit-invocation and permission-aware guidance but do not enforce authorization; imported skills stored inside AKB remain untrusted, non-executing data. A caller with independent shell or filesystem access can run the direct CLI or edit files under the operating system's permissions. Running the MCP server locally governs AKB's own network access only; a consuming AI agent may still send retrieved knowledge to its own external model provider. [Threat model and authorization boundaries](docs/permissions.md) | [Local MCP server](docs/mcp.md) | [Portable agent skills](docs/agent-skills.md)

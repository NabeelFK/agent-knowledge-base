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

Report vulnerabilities privately to the repository owner. Share the affected version, impact, and a minimal synthetic example. Remove private export contents, URLs, credentials, and vault paths from public issue reports.

# Knowledge creation, imports, and relevance overrides

Perform writes only when explicitly requested by the user and permitted by the active policy.

## Available MCP tools

- `akb_add_knowledge` (required `text`; optional `title`, `category`, `kind`)
  - `kind` enum: `prompt`, `skill`, `repository`, `tool`, `library`, `article`, `design_reference`,
    `dataset`, `other`, or `""`.
- `akb_import_file` (required `file` absolute path; optional `title`, `category`, `kind`)
- `akb_register_source` (required `url`; optional `dry_run`) — registers one public source URL offline without downloading media or contacting external hosts.
- `akb_set_relevance` (required `source_id`, `decision`; optional `reason`)
  - `decision` enum: `relevant`, `irrelevant`, `uncertain`, `clear`.

## Writing guidelines

- Confirm what the user wants saved. Preserve exact wording when wording matters (for example,
  prompts or commands), and distinguish user-authored content from generated summaries.
- Do **not** persist secrets, API keys, credentials, private environment variables, or unrelated
  personal data.
- Do **not** automatically save every conversation or import entire repositories.
- When saving useful material from the current conversation at the user's explicit request, use
  `akb_add_knowledge` with clean, secret-free text; do not claim automated conversation-history
  connectors exist.

## Approved file imports

- `akb_import_file` requires `knowledge.import`, `knowledge.write`, and `resources.write`, plus an
  owner-approved absolute file or directory (`akb permissions allow-import <path> --yes`).
- Only supported file extensions (`.md`, `.markdown`, `.txt`, `.prompt`, `.png`, `.jpg`, `.jpeg`,
  `.webp`) within `import_bytes` are accepted. Symlinks, junctions, hard links, and path traversal
  fail closed (`resource_outside_scope`).
- If an import is denied, explain the boundary and tell the owner how to approve the path locally;
  never read the file via shell or another tool to work around `resource_outside_scope`.

## Relevance overrides

- Use `akb_set_relevance` only when the user asks to mark a source `relevant`, `irrelevant`,
  `uncertain`, or `clear` an existing manual override. Manual overrides never delete knowledge.

# Configuration management

AKB shares one validated configuration schema across `config.toml`, the CLI, and authorized MCP
configuration tools.

## Available MCP tools

- `akb_get_config` (optional `key`, for example `intelligence.scope`)
- `akb_preview_config_update` (optional `updates` object, `resets` list)
- `akb_update_config` (optional `updates` object, `resets` list)

## Recommended workflow

1. Inspect the relevant setting with `akb_get_config`.
2. Preview proposed changes with `akb_preview_config_update` before applying consequential edits.
3. Explain what will change and apply permitted ordinary settings with `akb_update_config`.
4. Report the updated effective value.

## Restrictions and semantics

- **Sensitive settings are redacted and protected**: `akb_get_config` redacts values for sensitive,
  filesystem, and external-access settings (`paths.*`, `tools.*`, `whisper.model`, `whisper.sha256`,
  `ollama.endpoint`, `media.pace_seconds`, `media.automatic_download`, `ocr.python`, `ocr.*_dir`, `retention.*`).
- `akb_preview_config_update` marks sensitive keys as `approval_required: true, applicable: false,
  authorization: "local_administration"`. `akb_update_config` rejects them with
  `sensitive_configuration`.
- Never attempt to read redacted values or change sensitive settings by editing `config.toml` or
  running shell commands.
- Policy settings (`permissions.*`) are not configuration keys and are rejected (`unknown_setting`).
- Changing `intelligence.scope` affects future relevance checks only; it never deletes existing
  knowledge, clears manual overrides, downloads media, or automatically starts reassessment.

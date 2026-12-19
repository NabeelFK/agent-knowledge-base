# Backup and migration

## Back up a workspace

Stop the monitor and other commands that write to the workspace before making a backup. Copy the workspace with its SQLite database and published artifacts, the configuration file, and your vault and source exports if you use them. Keep the backup private. Include model files that would be costly to download again.

Back up the database and the rest of the workspace together. `akb sync` can rebuild the index and the detected resources from the JSON records. Your relevance decisions, collections and membership links, automated reassessment history, attachments, corrections, verifications and frame reviews are stored in `state.sqlite3`. Attached and imported files are in `library/`.

Process staging can be cleared with `akb clean` before the backup.

If you use agents, back up the policy file beside the selected TOML file. After a move, reset the copied policy, select a profile or restore your custom grants, and approve the import paths on the new machine. Those approvals depend on paths and filesystem identities. [Policy administration](permissions.md)

## Restore and check the workspace

On the new computer, install the package and restore the vault and workspace to user-controlled paths. Update absolute paths and tool locations in the local configuration. Relative artifact locations inside SQLite remain valid when the workspace moves as a unit.

Run `akb doctor`, `akb status` and `akb process --dry-run` against the restored configuration before processing a batch. If you use a vault, `akb init --vault <path>` adds any missing scaffold entries. For Telegram holds, follow [Backups and recovery](telegram-privacy.md#backups-and-recovery) to restore the workspace encryption key.

## Upgrade an older database

AKB uses SQLite schema version 12. The first writable open upgrades older databases. Read-only commands and dry runs leave the schema alone. Each migration uses one transaction, so an interrupted upgrade can resume from the prior complete version. Before upgrading, keep a versioned backup. To return to an older AKB version, restore the entire workspace from that backup.

Version 4 adds collections and reassessment. Versions 5–7 add the inbox, jobs, checkpoints and provider cooldowns. Version 8 keeps the earlier Discord capture state for [legacy maintenance](capture.md#retired-discord). Versions 9–11 add Telegram delivery, consent, replay protection and encrypted holds. Version 12 adds scoped agent execution requests. The upgrade preserves existing rows and leaves unknown historical scopes unknown.

Earlier unencrypted Telegram captures and pairings remain as they were. While those captures remain, setup and sync stop with `telegram_plaintext_present`; Telegram status shows `plaintext_legacy`. Review the earlier parts with the owner's inbox commands. After reviewing the [purge warning](telegram-privacy.md#purge-and-key-erasure), use `akb telegram purge` to remove the old captures before creating a new workspace key and consenting again. Purge cannot be undone.

After upgrading, run `akb sync` once. It builds the search index, and for schema version 1 also the resource registry, from your existing records. Until then, `akb search` explains what is missing and other reading commands keep working. The search index needs SQLite with FTS5. [Search messages](search.md#keep-the-index-current)

The search index is derived and can always be rebuilt, so it needs no separate backup. To add retained frames to earlier video sources, run `akb extract --source-id <id> --reprocess --no-download` before removing any sampled frames.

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

AKB v0.1.2 and v0.1.3 use SQLite schema version 13. Upgrading from any earlier version is supported, including directly from v0.1.0 and v0.1.1, which both use version 12. Opening an upgraded database with an earlier AKB is not. The earlier version stops with "File is not a supported AKB database" and changes nothing.

The first command that writes to the workspace upgrades the database. Read-only commands and dry runs leave it alone. AKB does this in one step:

1. It locks the database, so other AKB processes wait.
2. It saves a copy as `backups/state-schema-<version>-<id>.sqlite3` in the workspace, including recent changes that SQLite still holds in a separate file. It then checks the copy's integrity, version and row counts.
3. It upgrades in a single transaction. If the upgrade fails or the computer stops, the earlier database remains.

If AKB cannot save or verify the copy, it does not upgrade. Free some disk space, check your access to the `backups` folder and try again.

Later starts make no more copies. AKB never replaces or deletes a backup. You can delete one when you no longer need to go back. A backup holds the same private data as the database, so protect it in the same way. It covers the database only. For a complete backup, [copy the whole workspace and the configuration](#back-up-a-workspace) before you upgrade.

### Return to an earlier version

1. Stop the monitor, exit the tray and Setup, and close agent sessions that use AKB.
2. In the workspace, move `state.sqlite3` to another folder and keep it. Move `state.sqlite3-journal`, `state.sqlite3-wal` and `state.sqlite3-shm` with it if they exist.
3. Copy the backup from `backups` to `state.sqlite3` in the workspace.
4. Install the earlier version in the same location, then run `akb doctor` and `akb status`.

Work done after the upgrade is not in the restored database. Notes and downloaded media from that time stay on disk, but the earlier database does not know about them. The external requests counted since the upgrade are missing too, so your providers may have counted more than AKB shows. Restoring can bring back Telegram captures that you deleted since then. The configuration needs no change: v0.1.0 ignores the newer consultation setting.

### What each version adds

Version 4 adds collections and reassessment. Versions 5–7 add the inbox, jobs, checkpoints and provider cooldowns. Version 8 keeps the earlier Discord capture state for [legacy maintenance](capture.md#retired-discord). Versions 9–11 add Telegram delivery, consent, replay protection and encrypted holds. Version 12 adds scoped agent execution requests. Version 13 adds a record of external AI requests made outside the queue. The upgrade preserves existing rows and leaves unknown historical scopes unknown.

Earlier unencrypted Telegram captures and pairings remain as they were. While those captures remain, setup and sync stop with `telegram_plaintext_present`; Telegram status shows `plaintext_legacy`. Review the earlier parts with the owner's inbox commands. After reviewing the [purge warning](telegram-privacy.md#purge-and-key-erasure), use `akb telegram purge` to remove the old captures before creating a new workspace key and consenting again. Purge cannot be undone.

After upgrading, run `akb sync` once. It builds the search index, and for schema version 1 also the resource registry, from your existing records. Until then, `akb search` explains what is missing and other reading commands keep working. The search index needs SQLite with FTS5. [Search messages](search.md#keep-the-index-current)

The search index is derived and can always be rebuilt, so it needs no separate backup. To add retained frames to earlier video sources, run `akb extract --source-id <id> --reprocess --no-download` before removing any sampled frames.

# Backup and migration

Stop import, process, and cleanup commands before taking a backup. Copy the vault with its original exports, the AKB workspace with its SQLite database and published artifacts, and the machine-local configuration. Protect this backup like your vault. Include any model files that would be costly to re-download.

Back up the database and the rest of the workspace together. `akb sync` can rebuild the index and the detected resources from the JSON records. Your relevance decisions, collections and membership links, automated reassessment history, attachments, corrections, verifications and frame reviews are stored in `state.sqlite3`. Attached and imported files are in `library/`.

Process staging can be cleared with `akb clean` before the backup.

The optional agent policy is stored beside the selected TOML file, separately from SQLite. Back it up with your local configuration if you use it. After moving a workspace, reset any copied policy, select a profile or restore your custom grants through local administration, and reapprove the import paths needed on the new system. Policy and import boundaries are tied to local paths and filesystem identities. [Policy administration](permissions.md)

On the new computer, install the package and restore the vault and workspace to user-controlled paths. Update absolute paths and tool locations in the local configuration. Relative artifact locations inside SQLite remain valid when the workspace moves as a unit.

Run `akb init --vault <path>`, `akb doctor`, `akb status`, and `akb process --dry-run` before doing a bounded write run. The initializer adds missing scaffold entries. Keep a versioned backup before a software upgrade. AKB uses SQLite schema version 10 and upgrades an earlier file on the first writable open. Version 4 adds tables, indexes and triggers for collections and reassessment. Versions 5 to 7 add the inbox, queue, checkpoints and provider cooldowns. Version 8 adds Discord capture state. Version 9 adds separate Telegram receiver and delivery state, even when remote capture is disabled. Version 10 adds Telegram consent, replay protection after deletion, and durable cleanup records. Existing Telegram captures and pairings are preserved, and consent must be given explicitly before reconnecting. The upgrade preserves existing rows, including Discord state, and leaves unknown historical scopes unknown. Each version is one transaction, so an interrupted upgrade leaves a complete earlier version that the next attempt continues from. Reading commands and dry runs never upgrade. An earlier AKB version cannot open the file afterwards. To go back, restore the whole workspace from the backup.

After upgrading, run `akb sync` once. It builds the search index, and for schema version 1 also the resource registry, from your existing records. Until then, `akb search` explains what is missing and other reading commands keep working. The search index needs SQLite with FTS5. [Search messages](search.md#keep-the-index-current)

The search index is derived and can always be rebuilt, so it needs no separate backup. To add retained frames to earlier video sources, run `akb extract --source-id <id> --reprocess --no-download` before removing any sampled frames.

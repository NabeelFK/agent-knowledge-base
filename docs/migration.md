# Backup and migration

Stop import, process, and cleanup commands before taking a backup. Copy the vault with its original exports, the AKB workspace with its SQLite database and published artifacts, and the machine-local configuration. Protect this backup like your vault. Include any model files that would be costly to re-download.

Back up the database and the rest of the workspace together. `akb sync` can rebuild the index and the detected resources from the JSON records, but your relevance decisions, attachments, corrections, verifications and frame reviews exist only in `state.sqlite3`. Attached and imported files are in `library/`.

Process staging can be cleared with `akb clean` before the backup.

On the new computer, install the package and restore the vault and workspace to user-controlled paths. Update absolute paths and tool locations in the local configuration. Relative artifact locations inside SQLite remain valid when the workspace moves as a unit.

Run `akb init --vault <path>`, `akb doctor`, `akb status`, and `akb process --dry-run` before doing a bounded write run. The initializer adds missing scaffold entries. Keep a versioned backup before a software upgrade. AKB uses SQLite schema version 2 and upgrades a version 1 file the first time a command writes to it. The upgrade only adds tables. It runs in a single transaction, so an interrupted upgrade leaves the version 1 file unchanged. Listings and dry runs never upgrade. An earlier AKB version cannot open the file afterwards. To go back, restore the whole workspace from the backup.

After upgrading from schema version 1, run `akb sync` once to build the index and the resource registry from your existing records. To add retained frames to earlier video sources, run `akb extract --source-id <id> --reprocess --no-download` before removing any sampled frames.

# Backup and migration

Stop import, process, and cleanup commands before taking a backup. Copy the vault with its original exports, the AKB workspace with its SQLite database and published artifacts, and the machine-local configuration. Protect this backup like your vault. Include any model files that would be costly to re-download. Process staging can be cleared with `akb clean` before the backup.

On the new computer, install the package and restore the vault and workspace to user-controlled paths. Update absolute paths and tool locations in the local configuration. Relative artifact locations inside SQLite remain valid when the workspace moves as a unit.

Run `akb init --vault <path>`, `akb doctor`, `akb status`, and `akb process --dry-run` before doing a bounded write run. The initializer adds missing scaffold entries. Keep a versioned backup before a software upgrade. This foundation recognizes SQLite schema version 1. Future upgrades should provide explicit migrations and preserve source evidence.

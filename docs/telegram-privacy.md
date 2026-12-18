# Telegram privacy and operator guide

The Telegram receiver is under development and live access is disabled. This notice describes how AKB handles Telegram captures locally. A bot operator must provide a policy that matches their own deployment and identifies how to contact them.

## Data and consent

AKB is designed to receive deliberately submitted URLs, text, captions and supported files from the configured personal account in a private chat with one user-owned bot. AKB checks the numeric sender and chat IDs before saving a capture. It uses bot, account and message identifiers, timestamps, update offsets, limited file retrieval metadata, integrity hashes and delivery states to accept captures, recover interruptions, prevent duplicates and send receipts. Telegram operates the chat and file service. AKB keeps its encrypted local copy in the chosen workspace and the bot token and encryption key as separate entries in the operating system's credential store. AKB maintainers do not receive captures or tokens from a self-hosted installation.

Use `akb telegram notice` and read the operator's policy before opting in. Setup and polling require the current notice to be accepted for the configured account. Withdraw consent with `akb telegram disconnect`. Use `akb telegram purge --yes` to also erase the local held captures and the workspace encryption key. Telegram keeps unconsumed Bot API updates for at most 24 hours. An AKB receipt confirms that all supported parts of the message were accepted into the local inbox and remain on hold. A message without a receipt may need to be resent as a new message. Check the inbox first when possible. [Telegram Bot API update retention](https://core.telegram.org/bots/api#getting-updates)

## Retention and deletion

- Use `akb telegram list` to inspect status and part IDs, and `akb telegram show <submission-id>` to read an individual held part. Keep held evidence out of local imports, indexing, shared folders and backups. Manually copying held content to another location to import, index or process it bypasses the hold and is unsupported. AKB refuses held files by location and provenance, not by checksum, so it cannot detect such copies.
- The receiver expires held content seven days after the Telegram message timestamp, rounded up to the next hour, including pending or failed captures. Run `akb telegram expire` while the receiver is stopped or disconnected. For a short trial, purge at teardown. Operators remain responsible for timely deletion requests and deletion when they cease operating their bot.
- `akb telegram delete <capture-key> --yes` removes the message's local inbox rows and ledger entry, including accepted parts of a partially failed submission. `akb telegram purge --yes` also disconnects the receiver and clears the pairing and offset. Both queue deletion of associated files and temporary files before unlinking. If a file is locked, close it and run `akb telegram expire`. If the purge reports a pending directory scan, correct access to the managed directory and repeat purge. If the credential store is unavailable, unlock it and retry disconnect. Revocation and the logical purge commit before the credential store is accessed.
- A deletion fingerprint can remain for 48 hours from the later of deletion and message time, plus time until the next maintenance pass. The workspace retains a message-time cutoff to suppress older updates once fingerprints expire or the receiver is purged. A pending file-cleanup record retains an opaque local submission ID until the unlink completes.
- Local deletion leaves copies in Telegram, other clients and any existing export, snapshot or backup. Delete Telegram messages in the Telegram app where available. Revoke a retired bot token in BotFather and remove the bot if it is no longer needed. For supported API deletion limits, see [Telegram Bot API message deletion](https://core.telegram.org/bots/api#deletemessage).

## Maintainer and operator responsibilities

Telegram's bot terms require an accessible policy reflecting the deployment, appropriate minimization and deletion, and explicitly informed, individual, active and revocable consent for the voluntary submission use case. They require user data to be encrypted at rest and stored separately from the encryption key. They also prescribe breach notification as required by law and security remediation. These obligations apply to the bot operator. AKB provides disclosure, consent and lifecycle tooling and documents storage and technical limits. Each operator identifies their contact and handling practices, publishes an accurate policy through BotFather, administers access and credentials, manages retention and backup deletion, and handles incidents and requests. The terms provide a default policy only where it accurately fits the deployment. A single-user private bot should follow the applicable terms. [Telegram Bot Developer Terms, sections 4.1–4.5](https://telegram.org/tos/bot-developers) · [Telegram's standard bot privacy policy](https://telegram.org/privacy-tpa)

Before any approved trial, adapt and publish this notice for your bot. Include an operator identity and contact for privacy requests, the sole authorized account, the intended data and purpose, storage and recipients, retention and deletion including Telegram and backup copies, the withdrawal method, and a way to report an incident. Allow requests without requiring the bot to stay connected. Keep a private procedure to stop polling, revoke the token at BotFather, restrict storage access, investigate scope, and notify affected users and relevant authorities as applicable.

## At-rest encryption

AKB encrypts Telegram content before writing it to disk, with AES-256-GCM from the optional `cryptography` package. Each workspace has its own random key, kept in Windows Credential Manager, macOS Keychain or Linux Secret Service as an entry separate from the bot token and other workspaces. Encryption, record and file subkeys are derived from it with HKDF-SHA256. Account, bot and message identifiers and content fingerprints are replaced by keyed HMAC-SHA256 values. Every record and attachment write uses fresh random nonces, and each attachment file has its own random data key, so a retried or interrupted write never reuses a nonce under the same key. Attachments are encrypted in 64 KiB chunks bound to the part ID, chunk position, final chunk and total length, so truncation, reordering, extension and exchanging files between parts are detected. Each record and chunk is authenticated before use, and failures stop with a reason code. A damaged or truncated attachment is reported after any earlier chunks that passed authentication.

| Stored item | Protection |
| --- | --- |
| Message text, captions, URLs, attachment bytes, file names and formats, Telegram message IDs and timestamps, file retrieval metadata, update offsets | Encrypted |
| Bot, account and message identity, content fingerprints, deletion fingerprints | Keyed pseudonyms |
| Encryption key | OS credential store only. Never printed, logged or written to the workspace |

The following stay unencrypted because consent checks, keyless deletion, expiry and recovery must work when the key is missing or the credential store is locked:

- `telegram_privacy`: the consenting numeric account ID, the accepted notice, consent time and the replay cutoff time. Consent is checked before any credential access. The account ID is also the `telegram.user_id` setting.
- `telegram_vault`: a random workspace key ID, a keyed key check value, the creation time and an erasure flag.
- `telegram_link`: the retry time, failure count and reason code.
- `telegram_captures`: expiry rounded up to the hour, delivery state, receipt attempt count, retry time, reason code and the random local part IDs.
- Telegram inbox rows: the part ID, part kind (URL, text or file), encrypted file path and size, timestamps and hold status.
- Tombstone expiry times, pending cleanup IDs, and file sizes and times on disk. Encrypted sizes approximate plaintext sizes.

These choices are AKB's own. Telegram has not reviewed or approved them, and they do not certify compliance with its terms.

### Key recovery

Losing the credential entry makes held captures unreadable. Make a recovery export with `akb telegram key export --file <path>`. It is protected by a passphrase of at least 12 characters through scrypt and AES-256-GCM. Store the export and its passphrase apart from workspace backups. An export kept with an encrypted backup defeats the separation of data and key. Restore with `akb telegram key import --file <path>`. A wrong passphrase, a modified export, another workspace's export or a different key already stored is refused, and import never replaces a stored key. Moving a workspace to another device needs the export. A copied workspace shares the original's key, so purging either copy erases the key for both.

### Limits

Decrypted content exists briefly in process memory, which the operating system can page to disk or include in crash dumps. Protect the system volume with device encryption and prevent unapproved dumps and diagnostic uploads. `akb telegram show` writes plaintext to its output, and redirecting it creates an unprotected copy. Encryption does not protect against malware or another user who can act as the signed-in account, because the credential store releases the key to that session. Plaintext Telegram data stored by an earlier AKB version, and old copies in SQLite free pages, journals, backups, snapshots or filesystem residue, are outside this protection. AKB writes no log files of its own. Redirected monitor output and terminal history are outside its control.

### Purge and key erasure

`akb telegram purge` deletes held captures, then erases the workspace key from the credential store, then its record. It first shows this warning and asks you to type `purge`. With `--yes` it runs without a prompt, so read the warning before using it in scripts:

> Purge permanently erases this workspace's Telegram encryption key. Copies of this workspace with the same workspace identity share that key, so their held captures become unreadable too. Recovery exports and external backups are not destroyed. Together they can restore purged captures, so delete them separately if they must not be recovered. If no recovery export of the key remains, erasing it is irreversible.

Without a terminal and without `--yes`, purge shows the warning and changes nothing. If the credential store is unavailable, the workspace records that erasure is pending and refuses Telegram capture until the next purge, expiry or sync pass completes it. Purge never touches the bot token entries of other workspaces, the Discord credential or other workspace keys. Disconnecting and withdrawing consent keep the key. Purge cannot destroy recovery exports, backups, snapshots or copies outside the workspace. Together, an export and a backup can restore purged captures. Delete them separately when required.

## AI and original-source evidence

All Telegram-derived data stays on hold, including directly submitted content, links, captions and transport metadata. The Bot Terms separately refer to Telegram's Content Licensing terms, whose AI restrictions extend to deployment as well as training and list narrow, qualified exceptions. An independently authorized copy from the original publisher has different provenance. A Telegram message and its selected URL, preview, caption or metadata still came from Telegram. User consent to local capture does not settle whether Telegram permits user-directed AI inference or storage of derivatives. [Telegram Bot Developer Terms](https://telegram.org/tos/bot-developers) · [Telegram Content Licensing and AI Scraping Terms](https://telegram.org/tos/content-licensing)

Questions for future clarification from Telegram:

1. Does an opted-in bot owner's private, deliberately submitted original URL permit local fixed-model inference over evidence fetched independently and lawfully from the original publisher, with message text, captions, previews and transport metadata excluded from inference and indexing?
2. Does Telegram permit fixed-model inference over content voluntarily uploaded or typed by its author into that private bot chat? If so, what approval and consent are needed, and do retention, indexing or third-party inference change the answer?
3. What deletion and retention requirements apply to derived outputs and short-lived replay fingerprints? Does application-level encryption with the key in the OS credential store, and a separately stored recovery export, satisfy the at-rest and key-separation requirement for this self-hosted use, given the remaining unencrypted metadata listed above?

# Telegram privacy and operator guide

Telegram capture is experimental and off until the owner sets `telegram.enabled`. This guide explains how AKB handles Telegram captures on your own computer and what you take on when you run your own bot. It is not legal advice. Adapt the [privacy policy template](telegram-privacy-policy-template.md) for your bot.

## Who is responsible

Each installation runs independently. The person who runs the bot controls its workspace, captured data, token and encryption key.

The AKB maintainers publish the software and its documentation. They operate no capture service and host no databases. They receive no captured content, tokens, keys or usage data, and they manage no bots. They cannot see, recover or delete anything in your installation. AKB sends no telemetry and has no user accounts.

Telegram's Bot Developer Terms place their obligations on the developer who runs a bot. For an AKB bot that developer is you, the operator, even if you are its only user. The terms document no exemption for a private bot that only its owner uses. [Telegram Bot Developer Terms](https://telegram.org/tos/bot-developers)

| Area | AKB maintainers | Bot operator |
| --- | --- | --- |
| Role | Maintain AKB and its documentation | Create the bot, run AKB, choose what it collects and keep the data |
| Captured data | Never receive it | Hold it in their own workspace and answer for it |
| Credentials and keys | Never receive them | Protect the bot token, the encryption key and any recovery export |
| Privacy policy | Provide this guide and a template | Publish an accurate policy for their bot and keep it current |
| Consent, requests and deletion | Provide consent, withdrawal and deletion commands | Obtain consent, answer requests and delete data on time |
| Backups | Document what AKB cannot erase | Decide on backups and delete them when required |
| Incidents | Fix reported vulnerabilities in AKB | Contain incidents, revoke credentials and give any notice the law requires |
| Telegram compliance | Document AKB's design, limits and open questions | Decide whether their deployment meets Telegram's terms |

Report a vulnerability in AKB itself privately, as described in [Security](../SECURITY.md). An incident in your own installation is yours to handle. See [Security incidents](#security-incidents).

## Local data handling

AKB accepts URLs, text, captions and supported files that the configured personal account deliberately sends to your bot in a private chat. It checks the numeric sender and chat IDs before saving anything and discards other updates without storing their content. To accept captures, recover from interruptions, prevent duplicates and send receipts, it uses bot, account and message identifiers, timestamps, update offsets, limited file retrieval metadata, integrity hashes and delivery states.

Telegram operates the chat and file service and keeps its own copies under its policy. AKB encrypts held content in the workspace you choose. It stores the bot token and encryption key separately in the operating system's credential store. AKB sends no capture data to its maintainers.

Links you send are released from the hold and become ordinary sources; see [links and held content](telegram.md#links-and-held-content). Held captures, meaning text, captions and files you send directly, create no sources, processing jobs, search entries, AI requests or vault notes. Use `akb telegram list` to inspect status and part IDs, and `akb telegram show <submission-id>` to read one held part. Keep held evidence out of local imports, indexing and shared folders. Copying held content elsewhere to import, index or process it bypasses the hold and is unsupported. AKB recognizes held files by location and provenance, not by checksum, so it cannot detect such copies.

## Consent and withdrawal

- Read `akb telegram notice` and your published policy before opting in. Accept with `akb telegram consent --accept-policy telegram-v3`. Setup and polling require consent to the current notice for the configured account. Consent covers only messages sent after it is given, and a new notice version needs fresh consent.
- Withdraw consent at any time with `akb telegram disconnect`. It also removes the stored bot token. Held captures and the encryption key stay, so you can still read and delete them. `akb telegram purge` also erases the held captures and the key.
- Telegram keeps unconsumed updates for at most 24 hours. An AKB receipt confirms that all supported parts of a message were accepted, and says whether each link was queued for processing and each other part held. It never says that processing finished. Check the inbox where possible, then resend a message without a receipt as a new message. [Telegram Bot API update retention](https://core.telegram.org/bots/api#getting-updates)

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

The workspace file `telegram.health.json` holds the times of the last successful and failed polls and a reason code, so that AKB can show the connection state. It contains no identifiers and no content. After a longer outage, AKB sends one short notice to your own chat with the bot.

These choices are AKB's own. Telegram has not reviewed or approved them, and they do not certify compliance with its terms.

### Limits

Decrypted content can appear in process memory, which the operating system may page to disk or include in crash dumps. Protect the system volume with device encryption and control diagnostic uploads. `akb telegram show` writes decrypted content to its output, so redirecting it creates an unprotected copy. A process running as the signed-in account may be able to access the credential store. Encryption also leaves earlier plaintext data and copies in journals, backups, snapshots or disk residue outside this protection. The [login service](service-and-tray.md) writes operational status logs without message content or secrets. Protect redirected output and shell history separately. AKB has no key rotation.

## Retention and deletion

- Held content expires seven days after the Telegram message timestamp, rounded up to the next hour, including pending or failed captures. Expiry runs during sync and monitor passes. Run `akb telegram expire` while the receiver is stopped or disconnected. For a short trial, purge at teardown.
- `akb telegram delete <capture-key> --yes` removes the message's local inbox rows and ledger entry, including accepted parts of a partially failed submission. Deletion queues the associated files and temporary files before unlinking them. If a file is locked, close it and run `akb telegram expire`.
- `akb telegram remove` deletes all held captures and, after you confirm, the sources that only your Telegram links added. Use it when a deletion request covers released links as well. [What it removes and keeps](telegram.md#remove-everything-that-came-from-telegram)
- A deletion fingerprint can remain for 48 hours from the later of deletion and message time, plus time until the next maintenance pass. The workspace keeps a message-time cutoff that suppresses older updates once fingerprints expire or the receiver is purged. A pending file-cleanup record keeps an opaque local submission ID until the unlink completes.
- Local deletion leaves copies in Telegram, other clients and any existing export, snapshot or backup. Delete Telegram messages in the Telegram app where available. For API deletion limits, see [Telegram Bot API message deletion](https://core.telegram.org/bots/api#deletemessage).
- Answer deletion requests promptly, and delete all captures when you stop operating the bot. See [Stopping the bot](#disconnect-and-credential-revocation).

### Purge and key erasure

`akb telegram purge` withdraws consent, clears the pairing and offset, removes the stored bot token, deletes held captures, then erases the workspace key from the credential store, then its record. It first shows this warning and asks you to type `purge`. With `--yes` it runs without a prompt, so read the warning before using it in scripts:

> Purge permanently erases this workspace's Telegram encryption key. Copies of this workspace with the same workspace identity share that key, so their held captures become unreadable too. Recovery exports and external backups are not destroyed. Neither are the copies that AKB keeps in the workspace's `backups` folder before a database upgrade. Together they can restore purged captures, so delete them separately if they must not be recovered. If no recovery export of the key remains, erasing it is irreversible.

Without a terminal and without `--yes`, purge shows the warning and changes nothing. Revocation and the logical purge commit before the credential store is accessed. If the credential store is unavailable, the workspace records that erasure is pending and refuses Telegram capture until the next purge, expiry or sync pass completes it. If purge reports a pending directory scan, correct access to the managed directory and repeat purge. Purge never touches the bot token entries of other workspaces, a legacy Discord bot token entry or other workspace keys. Disconnecting and withdrawing consent keep the key.

## Backups and recovery

AKB sends nothing off the computer. It makes one kind of backup: a copy of the database in the workspace's `backups` folder before a version upgrade changes the database format. A workspace backup contains encrypted held captures and the unencrypted metadata listed above. The key is not in the workspace, so a workspace backup alone cannot be decrypted.

Local deletion, expiry and purge do not reach backups, including AKB's own copies in the workspace's `backups` folder, snapshots, synchronized copies or recovery exports. A surviving backup together with a surviving recovery export can restore purged captures. Choose one of these approaches and describe it in your policy:

- Keep the workspace out of backups and synchronized folders while Telegram capture is in use. This is the simplest choice for a trial.
- Keep backups only for a stated period, and delete or expire them in line with your policy.
- After a purge or a deletion request, delete affected backups and recovery exports when they must not be recoverable.

Restoring a backup can bring back captures that were deleted after the backup was taken. Captures past their expiry are removed at the next maintenance pass, but repeat any deletion made since the backup before resuming capture.

### Key recovery

Losing the credential entry makes held captures unreadable. Make a recovery export with `akb telegram key export --file <path>`. It is protected by a passphrase of at least 12 characters through scrypt and AES-256-GCM. Store the export and its passphrase apart from workspace backups. An export kept with an encrypted backup defeats the separation of data and key. Restore with `akb telegram key import --file <path>`. A wrong passphrase, a modified export, another workspace's export or a different key already stored is refused, and import never replaces a stored key. Moving a workspace to another device needs the export. A copied workspace shares the original's key, so purging either copy erases the key for both.

## Disconnect and credential revocation

- **Pause capture.** Stop `akb queue watch` and run `akb telegram disconnect`. This withdraws consent and removes the token from this computer, but the token stays valid at Telegram until you revoke it.
- **Revoke the token.** Revoke it in BotFather whenever it may have been exposed, when you retire the bot, or when you no longer use the receiver. Pairing again needs a new token, fresh consent and `akb telegram setup`.
- **Replace the key.** AKB cannot rotate the encryption key. If the key may have been exposed together with workspace data, treat the held captures as disclosed, purge, delete old recovery exports, and create a new key with `akb telegram key init`. A purged workspace gets a new workspace identity and key.
- **Stop operating the bot.** Purge the workspace, revoke the token, delete the bot in BotFather if it is no longer needed, delete the Telegram messages where possible, and delete recovery exports and backups that hold captures. Keep a way for people to reach you with requests until this is done.

## Security incidents

Examples include a lost or stolen computer, an exposed bot token, an exposed recovery export together with its passphrase, malware running as your account, captures from an unexpected account, and any unexpected outbound processing.

1. Stop the receiver. Stop `akb queue watch` and run `akb telegram disconnect`.
2. Revoke the bot token in BotFather.
3. Restrict access to the workspace, its backups and recovery exports.
4. Establish what was exposed. Encrypted captures without the key stay protected. If your signed-in account was compromised, treat the key, and so the held captures, as exposed.
5. Notify the people affected and any authorities, as applicable law requires. Captures can contain other people's personal data even when you are the bot's only user. Telegram's terms also expect breach notification as required by law and prompt remediation.
6. Purge and create a new key if the key may be exposed. Keep a private record of what happened and what you changed.

The AKB maintainers cannot access your data and cannot notify anyone on your behalf. If AKB itself caused or worsened the incident, report it privately as described in [Security](../SECURITY.md), without private content.

## Operator checklist

Before an approved trial or any use, adapt the [privacy policy template](telegram-privacy-policy-template.md) and publish it for your bot through BotFather. It should name you and a contact for privacy requests that works without the bot, the sole authorized account, the data and purpose, storage and recipients, retention and deletion including Telegram and backup copies, the withdrawal method, and how to report an incident. Keep a private procedure for the incident steps above. Telegram accepts its default bot privacy policy only where it accurately describes the deployment. [Telegram's standard bot privacy policy](https://telegram.org/privacy-tpa)

## Telegram compliance limitations

Telegram has not reviewed or approved AKB's encryption design, its remaining unencrypted metadata, its consent flow or any AI processing. Nothing in AKB certifies compliance with Telegram's terms. These questions are unresolved. An operator who turns on `telegram.enabled` accepts that risk, including processing of publisher copies under question 5. Directly sent content stays held and excluded from AI:

1. Does application-level encryption with the key in the OS credential store, and an optional separately stored recovery export, satisfy the requirement that user data is encrypted at rest and stored separately from its key?
2. Is the unencrypted operational metadata listed above acceptable?
3. Which obligations, such as a published policy, request handling and breach notification, apply to a self-hosted bot whose only user is its operator?
4. Does Telegram permit fixed-model inference that the bot's only user requests over content they typed or uploaded themselves, and do retention, indexing or third-party inference change the answer?
5. May AKB process evidence fetched independently and lawfully from the original publisher of a URL submitted through the bot, with Telegram message text, previews and metadata excluded?
6. What retention and deletion requirements apply to derived outputs and short-lived replay fingerprints?

## AI and original-source evidence

Directly submitted text, captions, files and transport metadata stay on hold. A link is released: AKB stores its URL in plain text as a source and may fetch and process the publisher's copy, which questions 4 and 5 leave unresolved. The Bot Terms separately refer to Telegram's Content Licensing terms, whose AI restrictions extend to deployment as well as training and list narrow, qualified exceptions. An independently authorized copy from the original publisher has different provenance. A Telegram message and its selected URL, preview, caption or metadata still came from Telegram. User consent to local capture does not settle whether Telegram permits user-directed AI inference or storage of derivatives. [Telegram Bot Developer Terms](https://telegram.org/tos/bot-developers) · [Telegram Content Licensing and AI Scraping Terms](https://telegram.org/tos/content-licensing)

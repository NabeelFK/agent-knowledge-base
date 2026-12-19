# Telegram capture

Telegram capture is experimental and off by default. The owner turns it on with `akb config set telegram.enabled true`. This owner-only setting cannot be changed by agents. Until it is on, AKB reads no bot token and makes no Telegram request. Each installation runs its own bot, and its operator is responsible for following Telegram's terms. Telegram has not reviewed AKB, and questions about AI use of Telegram-derived data remain open; see the [privacy and operator guide](telegram-privacy.md). Local capture through `akb capture` works independently.

## Configuration and commands

The receiver is designed for one owner-controlled BotFather bot per AKB installation. The owner sends URLs, text, and supported files to the bot in a private conversation from their personal Telegram account. AKB matches the numeric sender and private chat IDs against `telegram.user_id`. Group and channel messages are excluded. Native sharing or messaging is the workflow on iPhone, Android, and desktop.

The Telegram app does not show the numeric ID. Send your bot a message, then run `akb telegram identify`: it asks for the token with a hidden prompt, prints only the numeric IDs of private senders, stores nothing and leaves the messages pending. Prepare the ID with `akb config set telegram.user_id <id>`. The ID is an owner-only setting. Keep the bot token out of configuration files, environment variables, command-line arguments, and shared material. The receiver uses Windows Credential Manager, macOS Keychain, or Linux Secret Service through `secret-tool`.

Before connecting, read `akb telegram notice` and the bot operator's privacy policy. If you agree, record your consent with `akb telegram consent --accept-policy telegram-v3`. The receiver requires consent for the configured account and current notice. New consent only covers newly sent messages. Earlier pairings require explicit consent before reconnecting.

Telegram capture stores held content only in encrypted form and needs the optional encryption library: `pip install "agent-knowledge-base[telegram]"`. Core AKB works without it. Create the workspace encryption key with `akb telegram key init`, then make a passphrase-protected recovery export with `akb telegram key export --file <path outside the workspace>`. Setup and sync refuse to run without the library, without a matching key, or while unencrypted Telegram data from an earlier version remains. There is no plaintext fallback. See [encryption and key recovery](telegram-privacy.md#at-rest-encryption).

| Command | Purpose |
| --- | --- |
| `akb telegram status` | Inspect the gate, local pairing record, and recent delivery or receipt problems. This command reads only the workspace database. |
| `akb telegram identify` | Print the numeric IDs of private senders to your bot, using a hidden token prompt. Stores nothing and confirms no message. |
| `akb telegram setup` | Verify the bot identity and store its token using a hidden prompt. `--token-stdin` supports a trusted local credential source. |
| `akb telegram sync` | Run one bounded poll and delivery pass. The queue monitor runs the same pass continuously in the background, long-polling for a few seconds at a time so receipts follow within seconds. Owner commands wait up to 15 seconds for a running pass. |
| `akb telegram notice` and `akb telegram consent --accept-policy <id>` | Show the current local notice and explicitly accept it. |
| `akb telegram key init` | Create the workspace encryption key in the OS credential store, separately from the bot token. Repeating it changes nothing. |
| `akb telegram key status` | Check that the key is present and matches the workspace. The key itself is never shown. |
| `akb telegram key export --file <path>` and `akb telegram key import --file <path>` | Write or restore a passphrase-protected recovery export. Export refuses a path inside the workspace and an existing file. Import refuses a different workspace's key and never replaces another stored key. `--passphrase-stdin` supports a trusted local source. |
| `akb telegram list` | Inspect capture status, expiry and part IDs without decrypting. Use `--before` with the returned cursor to see older entries. |
| `akb telegram show <submission-id>` | Decrypt one held part to standard output for owner inspection. `--output <new file>` writes the bytes to a file instead. Use it for images in Windows PowerShell 5.1, whose redirection damages binary output. The file holds decrypted content: delete it when done. |
| `akb telegram delete <capture-key> --yes` | Erase a capture and every local part of that Telegram message. |
| `akb telegram remove` | Show, then remove after you confirm, [everything that came from Telegram](#remove-everything-that-came-from-telegram). `--dry-run` only shows it and `--yes` skips the prompt. |
| `akb telegram expire` | Apply the seven-day hold limit and retry interrupted file cleanup, including while disconnected. |
| `akb telegram disconnect` | Withdraw consent and remove the stored token. The encryption key and held captures stay, so captures remain readable and deletable. |
| `akb telegram purge` | Withdraw consent, clear the pairing, delete all local held captures, remove the stored token, and erase this workspace's encryption key. It shows the [purge warning](telegram-privacy.md#purge-and-key-erasure) and asks for confirmation. `--yes` skips the prompt for noninteractive use. Copies of the workspace share the key, and erasing the last recoverable key is irreversible. |

All commands accept `--json`. Setup, sync and identify need `telegram.enabled`. Lifecycle commands operate locally and work while it is off. The pairing record shown by status can persist after the token is removed and consent withdrawn. Local deletion leaves copies held by Telegram. Each installation runs its own bot, and its operator is responsible for the bot's privacy policy, requests and incidents. See the [privacy and operator guide](telegram-privacy.md) and the [privacy policy template](telegram-privacy-policy-template.md).

## Delivery and receipts

Telegram keeps unconsumed updates for at most 24 hours. Telegram's sent indicator means Telegram received the message. An AKB receipt follows durable acceptance of all capture parts and says what happened to each: a link was queued for processing, was already queued, or was already in AKB, and other parts were saved and held. A receipt never says that processing finished. Check the inbox if possible and resend captures without a receipt. A resend can be a new submission. An interrupted receipt attempt can produce a repeated receipt. AKB cannot notify you about expiry of a capture it never received. [Telegram update retention](https://core.telegram.org/bots/api#getting-updates)

The receiver records update work before acknowledging it to Telegram. The same Telegram message and part map to the same inbox submission. Supported attachments are PNG, JPEG, WebP, UTF-8 text, and Markdown, within the configured inbox limit and the hosted Bot API download limit. A message that AKB cannot accept, such as a video, gets one reply that names the reason ("Not saved in AKB." or "Partly saved") without repeating its content. A bad attachment can leave a successfully accepted caption or URL in the inbox. Inspect `akb telegram status` for the reason. [Telegram file limits](https://core.telegram.org/bots/api#getfile)

## Links and held content

A link you send becomes an ordinary source through the same path as local capture. AKB registers its URL in plain text, queues a processing job, and deduplicates it against sources you already have. With `media.automatic_download` on, the queue monitor fetches supported videos from their original publisher. The publisher copy then goes through the normal pipeline, including relevance decisions and synthesis by your configured intelligence providers, and becomes part of search and your notes. External providers still need their own authorization. The source records that it came from Telegram, but no Telegram account, bot or message identifiers. Telegram retention, `akb telegram delete` and `akb telegram purge` do not remove sources registered from links. [Remove everything that came from Telegram](#remove-everything-that-came-from-telegram) does.

Text, captions and files that you send directly stay under a compliance hold. Each held part is encrypted before it is written to `inbox/telegram-held`, and its delivery record is encrypted in the workspace database. Use `akb telegram show <submission-id>` to read a held part. Redirecting that output to a file creates an unencrypted copy outside the hold. Held parts are omitted from agent inbox tools and cannot be submitted by their held paths through standard import commands. AKB creates no source record, processing job, search entry, inference request, or vault note from held content. Keep held files in place and out of local capture folders. Copying held content elsewhere to import or process it bypasses the hold and is unsupported. Video attachments are not supported; send a link instead.

Instagram post and Reel links are recognized with or without the account name in the path. For an `instagram.com/share/` link, AKB asks Instagram which post it leads to before the first job, when the monitor may download. It sends one request without an account. If Instagram asks for a login, the job records `source_identity_unresolved` and downloads nothing; send the post's own link. A link that Telegram recognizes without `https://` is completed. A message that contains only links holds no separate text. [Capture from your phone](mobile.md)

## Remove everything that came from Telegram

`akb telegram remove` deletes the held messages and every source that only Telegram added. It lists them first and asks you to type `remove`. Use `--dry-run` to see the list without being asked. This cannot be undone.

For each source it deletes the registered link, its jobs, relevance decisions and collection memberships, the downloaded media, the extracted knowledge, its search entries and its note. Some things stay:

- **Notes you edited.** Any change counts, including text you added below the generated part or changed properties. The note and its images stay in the vault. Everything else about the source goes.
- **Sources you also added in another way**, such as with the browser button, `akb inbox` or an Instagram or TikTok export.
- **Resources you corrected, verified or attached something to.** They stay in the registry without the source.
- **Images that another note or canvas shows.**
- **Sources whose last job has an uncertain outcome.** Settle the job with the command that is shown, then repeat.

If a file is in use, its source stays listed and the command returns a nonzero exit code. Close the file and repeat the command. It works while Telegram capture is off. It keeps the bot token, your consent and the encryption key; use `akb telegram purge` for those. Copies at Telegram and in your backups are not removed.

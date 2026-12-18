# Telegram capture

Telegram capture is under development. Live access is disabled and the receiver has only been tested with simulated responses. Local capture through `akb capture` works independently.

## Configuration and commands

The receiver is designed for one owner-controlled BotFather bot per AKB installation. The owner sends URLs, text, and supported files to the bot in a private conversation from their personal Telegram account. AKB matches the numeric sender and private chat IDs against `telegram.user_id`. Group and channel messages are excluded. Native sharing or messaging is the planned workflow on iPhone, Android, and desktop.

The owner can prepare the numeric ID with `akb config set telegram.user_id <id>`. The ID is an owner-only setting. Keep the bot token out of configuration files, environment variables, command-line arguments, and shared material. The planned receiver uses Windows Credential Manager, macOS Keychain, or Linux Secret Service through `secret-tool`.

| Command | Purpose |
| --- | --- |
| `akb telegram status` | Inspect the gate, local pairing record, and recent delivery or receipt problems. This command reads only the workspace database. |
| `akb telegram setup` | Verify the bot identity and store its token using a hidden prompt. `--token-stdin` supports a trusted local credential source. |
| `akb telegram sync` | Run one bounded poll and delivery pass. The queue monitor can run the same pass in the background. |
| `akb telegram disconnect` | Remove the stored token while keeping the inbox and receiver ledger. |

All four commands accept `--json`. Setup, sync, and disconnect are gated in this build. No setting or environment variable opens the live-access gate. The local pairing record shown by status does not verify that a token remains in the credential store.

## Delivery and receipts

Telegram keeps unconsumed updates for at most 24 hours. Telegram's sent indicator means Telegram received the message. An AKB receipt follows durable acceptance of all capture parts into the inbox and confirms that processing is on hold. Check the inbox if possible and resend captures without a receipt. A resend can be a new submission. An interrupted receipt attempt can produce a repeated receipt. AKB cannot notify you about expiry of a capture it never received. [Telegram update retention](https://core.telegram.org/bots/api#getting-updates)

The receiver records update work before acknowledging it to Telegram. The same Telegram message and part map to the same inbox submission. Supported attachments are PNG, JPEG, WebP, UTF-8 text, and Markdown, within the configured inbox limit and the hosted Bot API download limit. A bad attachment can leave a successfully accepted caption or URL in the inbox without a receipt for the full message. Inspect `akb telegram status` for the reason. [Telegram file limits](https://core.telegram.org/bots/api#getfile)

Telegram submissions use a compliance hold. Capture bytes stay in inbox staging, with delivery provenance stored separately. Submissions create no sources or processing jobs and are excluded from search, inference, and automatic external processing. Telegram privacy, retention, deletion, encryption, and AI-policy obligations require separate review before live use.

# Telegram capture

Telegram capture is under development. Live access is disabled and the receiver has only been tested with simulated responses. Local capture through `akb capture` works independently.

## Configuration and commands

The receiver is designed for one owner-controlled BotFather bot per AKB installation. The owner sends URLs, text, and supported files to the bot in a private conversation from their personal Telegram account. AKB matches the numeric sender and private chat IDs against `telegram.user_id`. Group and channel messages are excluded. Native sharing or messaging is the planned workflow on iPhone, Android, and desktop.

The owner can prepare the numeric ID with `akb config set telegram.user_id <id>`. The ID is an owner-only setting. Keep the bot token out of configuration files, environment variables, command-line arguments, and shared material. The planned receiver uses Windows Credential Manager, macOS Keychain, or Linux Secret Service through `secret-tool`.

Before connecting, read `akb telegram notice` and the bot operator's privacy policy. If you agree, record your consent with `akb telegram consent --accept-policy telegram-hold-v1`. The receiver requires consent for the configured account and current notice. New consent only covers newly sent messages. Version 9 pairings require explicit consent before reconnecting.

| Command | Purpose |
| --- | --- |
| `akb telegram status` | Inspect the gate, local pairing record, and recent delivery or receipt problems. This command reads only the workspace database. |
| `akb telegram setup` | Verify the bot identity and store its token using a hidden prompt. `--token-stdin` supports a trusted local credential source. |
| `akb telegram sync` | Run one bounded poll and delivery pass. The queue monitor can run the same pass in the background. |
| `akb telegram notice` and `akb telegram consent --accept-policy <id>` | Show the current local notice and explicitly accept it. |
| `akb telegram list` | Inspect capture status and part IDs. Use `--before` with the returned cursor to see older entries. |
| `akb telegram delete <capture-key> --yes` | Erase a capture and every local part of that Telegram message. |
| `akb telegram expire` | Apply the seven-day hold limit and retry interrupted file cleanup, including while disconnected. |
| `akb telegram disconnect` | Withdraw consent and remove the stored token. Held captures stay available for deletion. |
| `akb telegram purge --yes` | Withdraw consent, clear the pairing, delete all local held captures, and remove the stored token. |

All commands accept `--json`. Setup and sync are gated in this build. Lifecycle commands operate locally. The pairing record shown by status can persist after the token is removed and consent withdrawn. Local deletion leaves copies held by Telegram. See the [privacy and operator guide](telegram-privacy.md).

## Delivery and receipts

Telegram keeps unconsumed updates for at most 24 hours. Telegram's sent indicator means Telegram received the message. An AKB receipt follows durable acceptance of all capture parts into the inbox and confirms that processing is on hold. Check the inbox if possible and resend captures without a receipt. A resend can be a new submission. An interrupted receipt attempt can produce a repeated receipt. AKB cannot notify you about expiry of a capture it never received. [Telegram update retention](https://core.telegram.org/bots/api#getting-updates)

The receiver records update work before acknowledging it to Telegram. The same Telegram message and part map to the same inbox submission. Supported attachments are PNG, JPEG, WebP, UTF-8 text, and Markdown, within the configured inbox limit and the hosted Bot API download limit. A bad attachment can leave a successfully accepted caption or URL in the inbox without a receipt for the full message. Inspect `akb telegram status` for the reason. [Telegram file limits](https://core.telegram.org/bots/api#getfile)

Telegram submissions use a compliance hold. Newly staged content lives under `inbox/telegram-held`, with delivery provenance in the workspace database. Use `akb inbox get <submission-id>` to locate a held part for local inspection. Held parts are omitted from agent inbox tools and cannot be submitted by their held paths through standard import commands. The receiver creates no source record, processing job, search entry, inference request, or vault note from the held content. Keep held files in place and out of local capture folders. Copying held content elsewhere to import or process it bypasses the compliance hold and is unsupported. AKB identifies held content by its Telegram provenance, so an independently obtained copy of the same original source is not held. At-rest encryption and Telegram's AI-policy requirements remain unresolved.

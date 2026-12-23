# Telegram capture

Telegram capture is experimental and off by default. The owner turns it on with `akb config set telegram.enabled true`. This owner-only setting cannot be changed by agents. Until it is on, AKB reads no bot token and makes no Telegram request. Each installation runs its own bot, and its operator is responsible for following Telegram's terms. Telegram has not reviewed AKB, and questions about AI use of Telegram-derived data remain open; see the [privacy and operator guide](telegram-privacy.md). Local capture through `akb capture` works independently.

## Create your personal bot

1. Install [Telegram](https://telegram.org/apps) on your phone or computer. Open it and sign in with your own phone number. If you are new to Telegram, follow the prompts to verify the number and create your personal account. On your phone, use this same account when sharing to AKB.
2. Open the verified [@BotFather](https://t.me/BotFather) account in Telegram. Tap **Start** if prompted, then send `/newbot`.
3. Enter a display name such as **My AKB Capture**. Then choose a unique username ending in `bot`, such as `my_akb_capture_bot` if available. The name appears in the chat. The username is what you search for or enter in the iPhone Shortcut.
4. BotFather replies with a link to your bot and an API token. Anyone with that token can control the bot. Keep it in a password manager or paste it directly into AKB's hidden prompt. Keep it out of terminal commands, config files, environment variables, screenshots, URLs, shared notes and messages to your bot.
5. In BotFather, send `/setjoingroups`, select your bot, and choose **Disable**. Leave inline mode off. Use the bot in a one-to-one chat and keep its link to yourself. BotFather's group privacy setting controls which group messages a bot receives. It does not prevent someone from opening a private chat with the bot. AKB checks both the sender ID and private chat ID against the owner ID you supply. [BotFather commands and token management](https://core.telegram.org/bots/features#botfather)
6. Adapt the [operator policy template](telegram-privacy-policy-template.md) and [publish it for your bot through BotFather](telegram-privacy.md#operator-checklist) before using the bot.

## Pair your bot with AKB

Use the same AKB configuration for every command below. If you ran setup with an explicit file, put `--config "path/to/config.toml"` after `akb` in each example, and replace the path with yours.

1. [Install AKB and run guided setup](installation.md#quick-installation-by-operating-system). Install the `telegram` extra in the same Python environment. From an AKB checkout with that environment active, run `python -m pip install ".[telegram]"`. The extra provides encryption. AKB also needs access to your OS credential store. Windows uses Credential Manager, macOS uses your login Keychain, and Linux needs `secret-tool` and a running, unlocked Secret Service. [Credential storage and key recovery](telegram-privacy.md#at-rest-encryption)
2. Open the link BotFather gave you, check the username, tap **Start** if prompted, and send a short test message from your own account. This message is for identifying your account.
3. On your computer, enable the receiver and ask AKB for the account ID. Paste the token into the hidden prompt when asked.

   ```text
   akb config set telegram.enabled true
   akb telegram identify
   ```

   `identify` prints the numeric IDs of pending private senders. It stores no token and consumes no messages. On a new bot used only by you, expect one ID. If you see several and cannot tell which is yours, use a fresh bot and send from your account alone before continuing. This setting accepts an account ID, not your bot's name or ID.
4. Replace `<your-user-id>` with the number from the previous step. Read your published policy and the AKB notice. If you agree, record consent using the policy ID in the notice. The current ID is `telegram-v3`. Consent applies to messages sent after you accept it, so send a new capture after pairing.

   ```text
   akb config set telegram.user_id <your-user-id>
   akb telegram notice
   akb telegram consent --accept-policy telegram-v3
   ```

5. Create the encryption key, make a passphrase-protected recovery export in a new file outside the workspace, and pair the bot. Replace the export path with a private location. Paste the bot token again when `setup` asks. Save the recovery file and its passphrase separately.

   ```text
   akb telegram key init
   akb telegram key export --file "<private path outside the workspace>"
   akb telegram setup
   akb telegram status
   ```

   Look for an enabled, configured, consented and paired workspace with encryption initialized. The status command reads local state. Use the first capture below to verify live delivery. If setup reports unencrypted legacy state, follow the [legacy recovery instructions](telegram-privacy.md#purge-and-key-erasure) before reconnecting.

## Send your first capture

Send `https://example.com/` to your bot in the private chat. On the computer, run `akb telegram sync` for one bounded poll, then run `akb inbox list` to check the result. The bot should send a receipt once AKB accepts the link. If you already added that link, the receipt may report it as existing or already queued. For a queued job, run `akb queue get <job-id>` using the job ID from the inbox or queue. The receipt confirms acceptance. Job status tells you what happened after that.

Use the [phone sharing and iPhone Shortcut guide](mobile.md) after the first capture works. For continuous collection while your computer is running, use `akb queue watch` or [configure login startup](service-and-tray.md#run-the-monitor-at-login). For an offline computer or paused collection, see [delivery and receipts](#delivery-and-receipts).

## Troubleshoot pairing and delivery

| What you see | What to check |
| --- | --- |
| No IDs from `identify` | Send a new private message to the right bot and try again with the token for that bot. Other apps polling the same bot can consume the update first. Use a dedicated bot with one receiver. |
| A Telegram connection or authorization error | Check Internet access and the token in BotFather. A rejected or revoked token needs replacement. If the bot is connected to a webhook or another poller, use a fresh dedicated bot or disconnect the other integration first. |
| Setup rejects consent, encryption or the credential store | Run `akb telegram status` and `akb telegram key status` with the same config. Check the owner ID, notice and consent, the `telegram` extra, and the unlocked OS credential store. Restore the matching recovery key if it is missing from an existing workspace. |
| Telegram shows sent, but there is no receipt | Send a new link after consent from your authorized account in the private chat, then run `akb telegram sync`. Check `akb telegram status` for cooldowns and recent problems. Messages sent before consent, from other accounts or in groups do not qualify. If the update expired, resend it. |
| Receipt arrives but processing has not finished | Check `akb inbox list` or `akb queue list`. [Inspect or run a job](inbox.md#manual-runs-and-continuous-monitoring). [Check attachment limits and held content](#links-and-held-content). |

## Disconnect or replace a token

Run `akb telegram disconnect` to withdraw consent and remove the stored token. Held captures and the encryption key remain. Set `akb config set telegram.enabled false` if you also want to turn the feature off. Removing captures and erasing the key are separate actions described below.

If a token is exposed, open your bot in BotFather and revoke the token in its **API Token** settings. Use BotFather's `/token` command to obtain a fresh token for the same bot. Disconnect in AKB to remove the old local token. To resume, enable the receiver if you turned it off, review and record consent again, and run `akb telegram setup` with the new token. Keep the existing encryption key. Test with a fresh private message sent after consent. [BotFather token management](https://core.telegram.org/bots/features#botfather)

## Configuration and commands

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

Telegram keeps unconsumed updates for at most 24 hours. Telegram's sent indicator means Telegram received the message. An AKB receipt follows durable acceptance of all capture parts and says what happened to each: a link was queued for processing, was already queued, or was already in AKB, and other parts were saved and held. A receipt never says that processing finished. Check the inbox if possible and resend captures without a receipt. A resend can be a new submission. If the connection breaks while AKB sends a receipt, AKB cannot know whether it arrived and does not send it again. `akb telegram status` then shows `telegram_receipt_uncertain`, and the capture itself is safe. A receipt that certainly never left your computer is sent later. AKB cannot notify you about expiry of a capture it never received. [Telegram update retention](https://core.telegram.org/bots/api#getting-updates)

### After an interruption

While Telegram is out of reach, the bot cannot answer. AKB retries by itself with pauses of at most one minute and needs no restart. If Telegram answers with a server error, the pauses grow to at most five minutes. After an outage of five minutes or more, the bot writes once: "AKB has reconnected to Telegram. Pending submissions are being retrieved." It does so at most once an hour.

The receipt for a message that waited in an outage says that it was received after a connectivity interruption, with the time it was sent and the delay. It is sent only after the message is stored. Messages that waited longer than Telegram's 24 hours are lost, and AKB cannot know about them.

`akb telegram status` and the tray show when Telegram last answered. A running monitor alone is not shown as a connection.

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

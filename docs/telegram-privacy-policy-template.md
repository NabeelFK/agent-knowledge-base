# Privacy policy template for an AKB Telegram bot

This template is for an individual who runs their own AKB installation and Telegram bot. You are the operator, and the policy is yours. The AKB maintainers are not a party to it and receive no data from your bot. It is not legal advice. Check it against [Telegram's Bot Developer Terms](https://telegram.org/tos/bot-developers) and the law that applies to you.

How to use it:

- Replace every `[bracketed]` item, and delete sentences that do not match your setup. An inaccurate policy is worse than a short one.
- Publish it where the authorized account can read it before consenting, and set it for your bot through BotFather.
- Update it, and ask for consent again, when you change what is collected, where it is stored, who can access it, or how long it is kept.
- The facts below match AKB's documented behavior in this version. See the [privacy and operator guide](telegram-privacy.md).

```markdown
# Privacy policy for [bot name] ([@bot_username])

Last updated: [date]

## Who runs this bot

This bot is run by [your name], the operator. It is a private capture bot that saves
links, notes and files into my personal knowledge base. It uses Agent Knowledge Base
(AKB), which I run on my own computer. The AKB developers do not
operate this bot and receive no data from it.

Privacy contact: [an email address or other contact that works without this bot].

## Who can use it

Only one Telegram account is authorized: [my own account / the named person]. The bot
discards messages from any other account without storing their content.

## What is collected and why

When the authorized account sends a message to this bot in a private chat, the following
is collected only to save that capture in my local knowledge base inbox:

- message text, captions and links;
- attached files of supported types (PNG, JPEG, WebP, plain text and Markdown) up to
  [size limit];
- Telegram account, bot and message identifiers, message times and file retrieval
  information;
- delivery records used to avoid duplicates and to send a receipt.

The bot does not collect contacts, location, or group or channel messages.

## Consent

Captures are saved only after the authorized account has read this policy and AKB's
notice and explicitly agreed. Consent covers messages sent afterwards. You can withdraw
it at any time by [contacting me / running `akb telegram disconnect` on my computer].
After withdrawal, no new messages are saved.

## Where it is stored and who can access it

Held captures are stored on [my personal computer] in [country]. Their content is encrypted
at rest with AES-256-GCM. The encryption key is kept separately in [Windows Credential
Manager / the macOS Keychain / the Linux Secret Service], apart from the bot token.
Some operational information stays unencrypted: the authorized account ID, the consent
record, delivery states, expiry times and file sizes. [A passphrase-protected recovery
copy of the key is kept [where], apart from backups. / No recovery copy of the key is kept.]

Only I can access the stored captures. I do not share, sell or publish them. Telegram
also stores the messages under its own privacy policy: https://telegram.org/privacy

## AI and other processing

Links sent to this bot are saved in plain text as sources in my knowledge base. My software may
download the linked content directly from its original publisher and process that copy,
including AI relevance decisions and summaries, search indexing and notes. Text and files
sent directly to the bot are kept on hold. They are not processed by AI, indexed,
published or used to train models. Publisher content is processed [on my computer only / by the listed external providers, with the selected text or images sent to them]. If this changes, I will update this policy and ask
for consent again first.

## Retention

Held captures expire seven days after the message was sent, within the
following hour once the software next runs. Short-lived deletion fingerprints, which
prevent a deleted message from being saved again, are kept for up to 48 hours.
Released links and any resulting source records follow [retention period and deletion procedure].
Backups: [the workspace is excluded from backups / backups are kept for [period] and
then deleted].

## Your choices

- Ask me to delete one capture or all of them at [contact]. I will respond within
  [period].
- Withdraw your consent at any time.
- Deleting a capture from my knowledge base does not delete the message in Telegram.
  Delete it in the Telegram app where possible.

When I stop operating this bot, I will delete all stored captures and recovery copies,
revoke the bot token and [delete the bot].

## Security and incidents

The bot token and the encryption key are kept in the operating system's credential
store, and [the computer uses device encryption and a sign-in password]. If a security
incident affects your data, I will stop the bot, revoke its credentials, notify you
without undue delay, and notify authorities where the law requires.

## Changes

I will date every change to this policy and ask for consent again before any change
to what is collected, how it is used or who can access it.
```

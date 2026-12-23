# Capture from your phone

You capture from a phone by sharing to the Telegram bot that you set up for AKB. Use the sharing that Instagram, TikTok, your browser and Telegram already have. There is no AKB app to install, no AKB server, and nothing on the phone holds your bot token. AKB collects what you sent the next time it runs on your computer.

Telegram capture is experimental and off by default. Set it up on your computer first with [Telegram capture](telegram.md), and read the [privacy and operator guide](telegram-privacy.md) before you turn it on.

## Before you start

1. [Create your own bot and pair it with AKB](telegram.md#create-your-personal-bot). Finish the first test capture before setting up sharing.
2. Install Telegram on your phone and sign in with the same Telegram account that you paired with AKB. Your conversation with the bot appears on every device signed in to that account, so the phone needs no pairing of its own.
3. Open the conversation with your bot once on the phone. Sending it a short message is a quick test: AKB replies after it has saved the message.

| iPhone and iPad | Android |
| --- | --- |
| ![QR code for the Telegram iPhone download page](images/qr-telegram-iphone.svg) | ![QR code for the Telegram Android download page](images/qr-telegram-android.svg) |
| [telegram.org/dl/ios](https://telegram.org/dl/ios) | [telegram.org/dl/android](https://telegram.org/dl/android) |

The codes open Telegram's official download links. Scan one with your phone's camera.

## Share from iPhone

1. In Instagram, TikTok, Safari or another app, tap **Share**.
2. Choose **Telegram**. If it is not in the row of apps, tap **More** and turn it on.
3. Choose your bot's conversation and tap **Send**.

After a few shares, iOS may suggest the bot's conversation in the share sheet directly. If an app offers **Copy link** instead, paste the link into the bot's conversation and send it.

## Share from Android

These steps have not been tested on an Android device yet, and the names in the menus may differ.

1. In Instagram, TikTok, Chrome or another app, tap **Share**.
2. Choose **Telegram**, or the bot's conversation if Android shows it in the row of suggested conversations at the top.
3. Choose your bot's conversation if Telegram asks, and tap **Send**.

If an app offers **Copy link** instead, paste the link into the bot's conversation and send it.

## What happens to what you share

| You share | What AKB does |
| --- | --- |
| An Instagram post or Reel link, including links that start with the account name | Queues it as an Instagram source |
| A TikTok link, including short `vm.tiktok.com` and `tiktok.com/t/` links | Queues it as a TikTok source and finds the full link before processing |
| Any other public web link | Registers it as a web reference. AKB does not fetch web pages by itself |
| An Instagram link that starts with `instagram.com/share/` | Queues it and asks Instagram which post it leads to before processing. If Instagram asks for a login instead, the source needs review: open the post and send its own link |
| Words, a caption or a file that you send directly | Saves it encrypted and on hold, without processing it |
| A video or voice message | Replies that it was not saved. Send the link to the video instead |

Share sheets sometimes send words along with the link, such as a caption or "Check out this video". The link is still queued. The words are saved on hold like any text you send, and the receipt counts them as a held item. A message that holds only links keeps no separate text.

Whether a link's video is downloaded and processed depends on your settings on the computer. With `media.automatic_download` on, the queue monitor fetches it from Instagram or TikTok and processes it like any other source. [Links and held content](telegram.md#links-and-held-content)

## Receipts

Telegram's sent indicator means Telegram has the message. AKB's reply is the receipt: it means AKB saved the message, and it says whether a link was queued, was already queued, or was already in AKB. It never means processing has finished.

When your computer is off or AKB is not running, Telegram keeps the message for up to 24 hours, and the receipt arrives after AKB collects it. After a lost connection, the receipt says that the message was delayed. AKB cannot answer while it is offline, so a missing receipt is the only sign on your phone. If the pending update expires, AKB cannot collect it even if the message still appears in your chat. Send it again. [Delivery and receipts](telegram.md#delivery-and-receipts)

## iPhone Shortcut

After pairing your Telegram bot with AKB, you can add **Send to AKB** to the iPhone share sheet. The Shortcut opens your bot’s conversation with the link filled in. Tap **Send** in Telegram to finish sharing.

The Shortcut holds your bot's username, which anyone can see in Telegram. It never holds the bot token, and it does not send anything on its own: Telegram sends the message when you tap **Send**.

![QR code for the Send to AKB Shortcut](images/qr-iphone-shortcut.svg)

1. Scan the code with your iPhone, or open [Send to AKB](https://www.icloud.com/shortcuts/de6b2a3e43154de79385f88c6b302942) on it, and add the Shortcut.
2. When it asks, enter your own bot's username without the @.
3. In an app that shares a link or text, tap **Share**, choose **Send to AKB**, and tap **Send** in Telegram. Check that Telegram opened your own bot chat. If the Shortcut is missing from the share sheet, check **Show in Share Sheet** in its Shortcuts settings and confirm the app is sharing a URL or text. [Show a shortcut in the share sheet](https://support.apple.com/guide/shortcuts/apd163eb9f95/ios)

### Build it yourself

You can create the same Shortcut in the Shortcuts app:

1. Create a new shortcut and name it **Send to AKB**.
2. Tap the info button, turn on **Show in Share Sheet**, and limit the input to **URLs** and **Text**.
3. Add the action **Text** and type your bot's username in it, without the @.
4. Add the action **URL Encode** and set its input to **Shortcut Input**.
5. Add the action **Open URLs** with this address. Put the result of **Text** in place of `[Text]` and the result of **URL Encode** in place of `[URL Encoded Text]`:

   ```text
   tg://resolve?domain=[Text]&text=[URL Encoded Text]
   ```

6. Share something to **Send to AKB**. Telegram opens your bot's conversation with the link typed in. Tap **Send**.

If a Telegram version opens the conversation without the text, use this address instead. Telegram then asks which conversation to share to:

```text
tg://msg_url?url=[URL Encoded Text]
```

To share your Shortcut with someone else, add an import question for the **Text** action first (**Details**, then **Setup**), so that each person enters their own bot's username when they add it. A Shortcut must never contain a bot token. [Share shortcuts](https://support.apple.com/guide/shortcuts/share-shortcuts-apdf01f8c054/ios) · [Import questions](https://support.apple.com/guide/shortcuts/add-import-questions-to-shared-shortcuts-apdf330fd3a0/ios) · [Telegram links](https://core.telegram.org/api/links)

# Capture from other devices

AKB collects small capture files from a folder on your computer and adds them to the [inbox](inbox.md). The [browser button](desktop.md), your own scripts and other programs can write these files. This page describes the folder and the file format.

To capture while browsing, start with [Capture from your computer](desktop.md). For a phone, see [Capture from your phone](mobile.md).

The local capture format was tested with synthetic files on Windows and Linux.

- [Set up the folder](#set-up-the-folder)
- [What happens to a file](#what-happens-to-a-file)
- [Videos from Instagram and TikTok](#videos-from-instagram-and-tiktok)
- [Fix a capture that does not arrive](#fix-a-capture-that-does-not-arrive)
- [File format](#file-format)
- [Write a client](#write-a-client)
- [Capture from a phone or another computer](#capture-from-a-phone-or-another-computer-experimental)
- [Security](#security)
- [Limitations](#limitations)

## Set up the folder

Capture is off until you choose a folder. Create it first. It must be outside the AKB workspace.

```text
akb config set capture.directory "D:/AKB Capture"
akb capture status
akb queue watch
```

`akb queue watch` collects files and processes eligible jobs. Use `akb capture scan` to collect files without starting a worker. Download and provider permissions still apply to any processing that follows.

Use a folder with files stored locally. AKB leaves files that would require a download unopened.

Try it:

```text
akb capture create --url https://github.com/owner/repo --note "Try this"
akb capture scan --dry-run
akb capture scan
```

| Command | Purpose |
| --- | --- |
| `akb capture status` | Folder, waiting files and refused files with their reasons |
| `akb capture scan` | Collect once. `--dry-run` changes nothing, `--limit` sets a maximum |
| `akb capture validate <file>` | Check one file without storing it |
| `akb capture import <file>` | Submit one file from anywhere, such as a USB drive. The file stays |
| `akb capture browser` | Show where the [browser button](desktop.md) is and how to add it |
| `akb capture create` | Write a capture file from a URL, text or a file. `--directory` selects another folder |

Every command accepts `--json`. To add something directly on the computer that runs AKB, `akb inbox add` is shorter.

## What happens to a file

| State | Where the item is | What it means |
| --- | --- | --- |
| Created | With the program that wrote it | Nothing has reached AKB |
| Delivered | In the capture folder | AKB has not read it, for example because it is not running |
| Accepted | In the AKB inbox | The submission is stored and the capture file is removed |
| Queued, completed | In the [queue](inbox.md#job-states) | Processing waits, runs or is finished |

A client can only confirm that it wrote the file. AKB collects it the next time it looks at the folder.

AKB removes a capture file only after the submission is stored. If AKB stops in between, the file is still there. The next scan recognizes it and only removes it. The database and the folder cannot change in one step, so a file can briefly exist in both places. It never causes a second submission.

### Repeated files and repeated shares

| Situation | Result |
| --- | --- |
| The same capture arrives again, also under another name | Recognized by its ID. Nothing new is stored |
| You share the same link twice | Two submissions, one source, one job |
| An ID arrives again with different content | The new file moves to `rejected`. The stored submission does not change |

A capture does not raise the priority of waiting work. It also does not restart a job that used all its attempts. Such a file waits until you decide about the job.

## Videos from Instagram and TikTok

AKB accepts a video link without downloading anything. A shared link usually has no caption, so only the video can show whether it fits your topics. AKB downloads it only with your permission:

- Once for all monitor sessions: `akb config set media.automatic_download true`. It is off by default.
- For one monitor session: `akb queue watch --allow-download`. `--no-download` keeps a session local even when the setting is on.
- `akb queue run` downloads unless you pass `--no-download`.

Video processing uses yt-dlp to acquire media and FFmpeg to extract audio and frames. Transcription also needs a Whisper-enabled FFmpeg build and model. Media requests follow `media.pace_seconds`. [Media setup](installation.md#media-tools-and-model-verification)

With permission, a video whose caption is missing, short or vague is processed like this. A caption that is clearly outside your topics never leads to a download:

1. AKB downloads the video and extracts its transcript and, when OCR is on, the text on screen.
2. That text goes through the same topic check as a caption. Sharing a video does not make it relevant.
3. A video that fits your topics becomes knowledge and is searchable. A video outside them becomes `irrelevant`, is kept as such and is not processed again when you share it again. When the text stays unclear and image analysis is on, AKB describes a few frames and checks once more. If that does not decide it either, the source waits in review with the flag `media_relevance_unconfirmed`.

Without permission, the job ends with `needs_review` and the flag `media_download_not_permitted`. Nothing is lost. When you turn on `media.automatic_download`, the running monitor queues such earlier captures again by itself, in batches of 20, and processes them. While the setting is off, the monitor reports how many captures wait for it (`waiting_for_download_permission`).

- A TikTok short link such as `vm.tiktok.com/...` or an Instagram link that starts with `instagram.com/share/` is resolved to its real address before its first job, with the same pacing, when the monitor may download. If that fails, the job records `source_identity_unresolved` and downloads nothing. A short link that already has a result cannot be resolved automatically. See [A short link cannot be resolved](recovery.md#a-short-link-cannot-be-resolved).
- A download that the platform refuses is recorded (`access_unavailable`, `download_auth_required` or `video_missing`) and not tried again by itself. A temporary failure, such as a rate limit, waits and retries like any other job.
- A caption that only announces what the video shows is not enough for a finished record. AKB gets the video when it may, and otherwise the result stays `incomplete`.
- You can still decide yourself: `akb relevance relevant <source-id>` or `irrelevant`, then `akb inbox add --source-id <source-id> --reprocess`.
- Sharing a video again that is still in review queues one new job. Results that the earlier job stored, such as the download and transcript, are reused.
- Permission to download never permits an external AI provider. Captures held by Telegram stay outside this processing.

### Process a group of earlier imports

Queue the uncertain sources of a collection without deciding that they are relevant:

```text
akb collections import-instagram
akb queue add --collection "<name>" --limit 20 --dry-run
akb queue add --collection "<name>" --limit 20
```

The first command turns your imported Instagram folders into collections. `akb queue add` selects sources in review unless you choose `--relevance undecided` or `--relevance relevant`. It records no relevance decision, skips sources that you marked `review` or `irrelevant`, and leaves out videos that were already examined and jobs with an uncertain outcome. Run it again for the next group. The download permissions above apply when the jobs run.

## Fix a capture that does not arrive

`akb capture status` names the reason. AKB never deletes a file that it did not accept.

| Reason | Meaning | What to do |
| --- | --- | --- |
| `incomplete_capture` | The end of the file is missing | Usually nothing. If it stays, share the item again and delete the file |
| `attachment_missing`, `attachment_incomplete` | The image or document is missing or incomplete | Put the complete file next to the capture |
| `cloud_placeholder` | The file is only in the cloud | Make the file available locally |
| `file_unavailable`, `file_changing` | Another program uses the file | Nothing. AKB tries again |
| `reconciliation_required`, `attempt_limit_reached` | An earlier job for this source needs you | [Recovery](recovery.md) |
| `capture_unavailable` | The folder is missing, for example on a disconnected drive | Connect it. AKB does not create it |

These files wait in the folder. The monitor retries an unchanged incomplete file up to three times, with at least 30 seconds between attempts. After that, it tries again when the file changes or you run `akb capture scan`. `stalled` marks files that have waited for more than a day.

A file that cannot be accepted moves to the `rejected` folder. Correct it, check it with `akb capture validate`, and move it back. AKB does not empty this folder. If the move fails, the original stays in place. Fix the folder permissions or release the file, then run `akb capture scan` to try again.

## File format

One JSON object in UTF-8, at most 1 MiB, with a name that ends in `.akb.json`. AKB ignores all other files in the folder. Use `<id>.akb.json`.

```json
{
  "akb_capture": 1,
  "id": "7f0c1c52-9a51-4c0e-8f5e-2a4f1f6f9b10",
  "created_at": "2026-01-05T10:15:00+05:00",
  "url": "https://www.instagram.com/reel/ABC123/",
  "client": "my-shortcut"
}
```

| Field | Required | Content |
| --- | --- | --- |
| `akb_capture` | Yes | Format version, the number `1` |
| `id` | Yes | A new unique ID for every share: 16 to 64 letters, digits or hyphens. Upper and lower case count as the same |
| `created_at` | Yes | ISO 8601 time with a time zone |
| `url`, `text`, `attachment` | Exactly one | What you captured |
| `title` | | Up to 200 characters |
| `note` | | Up to 1,000 characters |
| `collection` | | Name of a collection. AKB creates it if it does not exist |
| `priority` | | Whole number from 0 to 100 |
| `client` | | Label of the program that wrote the file, up to 40 letters, digits, spaces, dots, hyphens or underscores |
| `source_app` | | Label of the app you shared from, same rules |

An empty text or `null` counts as absent. Any other field makes the capture invalid. A change of meaning will get a new version number.

`client`, `source_app` and `created_at` are stored as the file states them. They are descriptions, not proof of origin. Leave out device names and personal details.

### Attachments

```json
"attachment": {
  "file": "7f0c1c52-9a51-4c0e-8f5e-2a4f1f6f9b10.png",
  "sha256": "64 hexadecimal digits"
}
```

The file lies next to the capture file. Its name is the capture ID with one of these extensions: `.png`, `.jpg`, `.jpeg`, `.webp`, `.txt`, `.md`, `.markdown`. The checksum tells AKB when the file has arrived completely. The size limit is `inbox.max_submission_bytes`, 10 MiB by default. Video, audio, PDF and HEIC files are not supported.

## Write a client

1. Create a new `id` once per share. Keep it if you write or send the same capture again.
2. Write the attachment first, if there is one, and the capture file last.
3. Write to a temporary name such as `.tmp` and rename the file when it is complete, if your platform allows it. AKB also copes with files that grow slowly.
4. Report "saved", not "processed".
5. Keep the item and show an error if the folder cannot be written.

Do not resolve links or download media. AKB recognizes short links and tracking parameters itself.

A program on the same computer can also call `akb capture create`.

If a share contains text with a link, put the link into `url`. A link inside `text` is stored as plain text.

## Capture from a phone or another computer (experimental)

You send links, text and supported files to a Telegram bot that you create and control, from Telegram's own share and message features on iPhone, Android and desktop. AKB collects them when it runs. Links become ordinary sources queued for processing; text and files you send directly stay encrypted on hold. Telegram is off by default; turn it on with `akb config set telegram.enabled true` after reading the privacy guide. Telegram's developer rules on AI use of such content are unresolved, and each bot operator carries that responsibility. Local capture and everything else work without a Telegram account. [Telegram capture](telegram.md) · [Capture from your phone](mobile.md) · [Privacy and operator guide](telegram-privacy.md)

### Retired: Discord

Discord capture was planned earlier and never released. Its transport has been removed. Two legacy maintenance commands remain. Neither contacts Discord or can set it up again:

- `akb discord status` reports, without a connection or any change, whether this workspace still has a Discord bot token entry in the credential store, how many Discord messages a development build recorded, how many of those still hold undelivered content, and how many sources came from Discord.
- `akb discord disconnect` removes only this workspace's Discord bot token entry. Telegram tokens and keys, other workspaces' entries, recorded messages and captured items stay. Reset the token in the Discord Developer Portal if it was ever used. AKB never stored tokens supplied through systemd or `AKB_DISCORD_TOKEN`, so remove those where they are set.

Recorded Discord messages stay in the workspace database, and items that reached the inbox remain ordinary sources. AKB no longer processes undelivered Discord messages and never deletes any of them by itself. An old `[discord]` section in the configuration file is ignored and kept, with one warning about unsupported fields. You can delete it.

## Security

- **Anyone who can write to the folder can submit items.** Keep write access limited to senders you trust.
- A capture can add material to the queue, and nothing else. The format has no field for commands, paths, providers, permissions, downloads or approvals.
- Captured text is treated as untrusted evidence, like all imported content.
- AKB checks a URL without opening it. Local addresses, addresses with a password and unusual ports are refused.
- AKB reads only regular files with a capture name, and the attachment with the same ID. It does not follow links or junctions.
- Agents cannot read or change `capture.directory`. An agent with the permission to inspect the inbox sees captured submissions with the channel `capture`, but not their notes.
- AKB opens no network port for capture.

These checks limit what a file can do. They do not isolate AKB from other programs that run under your account.

## Limitations

- Capture from a phone or another computer needs Telegram and is experimental.
- A captured Reel or TikTok link needs your decision before AKB processes the video. [Videos from Instagram and TikTok](#videos-from-instagram-and-tiktok)
- AKB checks that a capture file is unchanged before it removes the file. A program that replaces the file between these two steps can lose the replacement.
- While a job runs, the monitor does not look at the folder. New files wait until the job ends.
- `.akb.json` files in subfolders are ignored.
- Network drives are not tested.

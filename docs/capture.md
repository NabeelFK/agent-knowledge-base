# Capture from other devices

AKB collects small capture files from a folder on your computer and adds them to the [inbox](inbox.md). Your own scripts and other programs can write these files. This page describes the folder and the file format.

**Capture from a phone or another computer is not available yet.** [What is planned](#planned-capture-from-a-phone-or-another-computer)

The format was tested with synthetic files on Windows and Linux, not with phones or synchronization services.

- [Set up the folder](#set-up-the-folder)
- [What happens to a file](#what-happens-to-a-file)
- [Videos from Instagram and TikTok](#videos-from-instagram-and-tiktok)
- [Fix a capture that does not arrive](#fix-a-capture-that-does-not-arrive)
- [File format](#file-format)
- [Write a client](#write-a-client)
- [Planned: capture from a phone or another computer](#planned-capture-from-a-phone-or-another-computer)
- [Security](#security)
- [Limitations](#limitations)

## Set up the folder

Capture is off until you choose a folder. Create it first. It must be outside the AKB workspace.

```text
akb config set capture.directory "D:/AKB Capture"
akb capture status
akb queue watch
```

`akb queue watch` collects new files whenever it looks for work. Without the monitor, use `akb capture scan`. Both only add submissions to the queue. Downloads, external providers and processing keep their own rules.

AKB reads any folder on your computer, but it does not support or test a particular synchronization service. If a service synchronizes the folder anyway, set the folder to stay on your computer ("Always keep on this device" in OneDrive and iCloud for Windows). AKB does not open files that exist only in the cloud, because that would start a download.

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
| `akb capture create` | Write a capture file from a URL, text or a file. `--directory` selects another folder |

Every command accepts `--json`. To add something directly on the computer that runs AKB, `akb inbox add` is shorter.

## What happens to a file

| State | Where the item is | What it means |
| --- | --- | --- |
| Created | With the program that wrote it | Nothing has reached AKB |
| Delivered | In the capture folder | AKB has not read it, for example because it is not running |
| Accepted | In the AKB inbox | Stored permanently. The capture file is removed |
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

AKB accepts a video link without downloading anything. The link contains no caption, so AKB cannot tell whether the video fits your topics. Its first job therefore ends with `needs_review`, even if the monitor may download. A note in the capture does not change this.

To process such a video:

```text
akb sources list --status review
akb relevance relevant <source-id>
akb inbox add --source-id <source-id> --reprocess
akb queue watch --allow-download
```

The last three commands are all necessary. The decision alone does not start the job again, and `--allow-download` applies only to that monitor session. `akb queue run` downloads without the option. Downloads need yt-dlp, FFmpeg and a speech model. [Setup](../README.md)

- If you mark the link before its first job starts, you do not need `--reprocess`.
- Sharing the link again adds a submission, but it does not start a job that ended with `needs_review`. Nothing is lost. The steps above still work.
- If the job runs without download permission after your decision, it ends as `incomplete`. Queue it again with `--reprocess`.
- TikTok links work the same way. A short link such as `vm.tiktok.com/...` also needs its real address first: `akb sources resolve <source-id>`.

Processing every captured video automatically, after you allow it once, is planned.

## Fix a capture that does not arrive

`akb capture status` names the reason. AKB never deletes a file that it did not accept.

| Reason | Meaning | What to do |
| --- | --- | --- |
| `incomplete_capture` | The end of the file is missing | Usually nothing. If it stays, share the item again and delete the file |
| `attachment_missing`, `attachment_incomplete` | The image or document is still on its way | Wait for the synchronization |
| `cloud_placeholder` | The file is only in the cloud | Keep the folder on this device |
| `file_unavailable`, `file_changing` | Another program uses the file | Nothing. AKB tries again |
| `reconciliation_required`, `attempt_limit_reached` | An earlier job for this source needs you | [Recovery](recovery.md) |
| `capture_unavailable` | The folder is missing, for example on a disconnected drive | Connect it. AKB does not create it |

These files wait in the folder. The monitor looks at an incomplete file again only after it changes. `stalled` marks files that have waited for more than a day.

A file that can never be accepted moves to the `rejected` folder inside the capture folder, so you can see it next to the others. Correct it, check it with `akb capture validate`, and move it back. AKB does not empty this folder.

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

## Planned: capture from a phone or another computer

You cannot use this yet, and details can change. The commands `akb discord setup` and `akb discord sync` exist, but they refuse to run and do not contact Discord.

AKB will receive items through a private Discord channel that you own. Items wait there while your computer is off. AKB collects them when it runs and adds them to the same inbox.

- **Optional.** It is off until you set it up. Local capture and everything else work without a Discord account.
- **Your own channel.** You create the server, the channel and its access. AKB runs no server and opens no port.
- **Limited access.** The part that receives can only read, and setup limits it to that one channel. Each phone that uses the Shortcut gets its own access, which you can revoke alone.
- **Not for confidential material.** Discord can read what you send through it.
- **Protected bot token.** Windows Credential Manager, the macOS Keychain or the Linux keyring keeps it. AKB never writes it to a file or to its database. Without such a store, setup stops. [Credential sources](configuration.md#discord)
- **A clear start.** You send the message `AKB setup` to the channel. AKB collects what comes after it, and nothing older. If there are several such messages, you choose one. Setup reports how many earlier messages stay out.
- **No lost position.** An interrupted run continues where it stopped. If you change the channel, each channel keeps its own position. Removing the bot token keeps everything that was already recorded.

| Platform | Planned way | Still open |
| --- | --- | --- |
| iPhone, iPad | A ready-made Shortcut in the share sheet | What Instagram and TikTok pass on |
| Android | Share or paste with the Discord app | Whether sharing works well enough on real devices |
| Other computers | Paste into the channel with the Discord app or website | Whether a browser button is worthwhile |

The planned file types are the ones in [Attachments](#attachments). Uploaded videos are not included. Links to videos are.

Simulated tests cover text, links and attachments reaching the existing inbox, including collection by the queue monitor. A message with several links or files can create several submissions. Text alongside a link or file becomes a note. When it exceeds the note limit, the note points to the full text retained in source provenance.

An unsupported file, an oversized file or a file that fails validation can be reported without blocking other submissions from the message. Temporary failures get bounded retries. The owner-only status command reports recorded delivery problems and retry times. Discord message and channel IDs and signed attachment URLs are excluded from the agent inbox view.

Live transport validation and the review of Discord's developer rules are still pending. If Discord removes a message before collection, AKB cannot recover it. AKB uses the first collected version of each message and ignores later edits.

## Security

- **Anyone who can write to the folder can submit items.** This includes people you share the folder with. If a service synchronizes it, that service can read every capture until AKB removes it, and may keep deleted versions.
- A capture can add material to the queue, and nothing else. The format has no field for commands, paths, providers, permissions, downloads or approvals.
- Captured text is treated as untrusted evidence, like all imported content.
- AKB checks a URL without opening it. Local addresses, addresses with a password and unusual ports are refused.
- AKB reads only regular files with a capture name, and the attachment with the same ID. It does not follow links or junctions.
- Agents cannot read or change `capture.directory`. An agent with the permission to inspect the inbox sees captured submissions with the channel `capture`, but not their notes.
- AKB opens no network port for capture.

These checks limit what a file can do. They do not isolate AKB from other programs that run under your account.

## Limitations

- Capture from a phone or another computer is not available yet.
- A captured Reel or TikTok link needs your decision before AKB processes the video. [Videos from Instagram and TikTok](#videos-from-instagram-and-tiktok)
- AKB checks that a capture file is unchanged before it removes the file. A program that replaces the file between these two steps can lose the replacement.
- While a job runs, the monitor does not look at the folder. New files wait until the job ends.
- `.akb.json` files in subfolders are ignored.
- Network drives are not tested.

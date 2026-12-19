# Import saved Instagram posts and Reels

AKB reads saved-post and saved-collection JSON files from an Instagram export. The import runs offline. It registers links and keeps any captions and metadata supplied in the export.

## Request your export

1. Sign in to Instagram on the app or web with the profile that saved the posts. In Settings, open **Accounts Center** or **Meta Account**, then **Your information and permissions → Export your information**.
2. Create an export for your Instagram profile and choose **Export to device**. Choose the **Saved** category if it appears, select a date range that covers the saved posts, choose **JSON**, and select **Start export**.
3. Return to **Export your information** to download the archive when it is ready. Extract it and search the extracted folders for the saved-post and collection files below. Keep both copies in private storage. Labels and folder layouts can vary across accounts and app versions. [Instagram Help Center](https://help.instagram.com/181231772500920)

## Import and inspect your sources

Locate `saved_posts.json` and, when provided, `saved_collections.json`. Give AKB both paths to retain collection memberships. Omit `--collections` if there is no collections file. If you configured a vault, omitting `--posts` uses the two standard filenames under the vault's `99 - System/Imports/Instagram` directory.

```text
akb import instagram --posts "saved_posts.json" --collections "saved_collections.json" --dry-run
akb import instagram --posts "saved_posts.json" --collections "saved_collections.json"
akb sources list --platform instagram
akb status
```

Use `--since 2025-01-01` or `--until 2026-01-01` to filter by saved date. `--since` includes midnight UTC on that date and `--until` excludes it. A date filter skips entries with no usable timestamp. AKB deduplicates post IDs across URL variants, reimports and collections. Collection-only links can become source records. The import counts and skips invalid entries. An unreadable or invalid JSON document stops the import before AKB writes changes.

AKB retains the original entries alongside normalized captions, creator information, hashtags and memberships. If a caption needed text repair, the original is still available.

## Process a Reel or capture a new one

Bulk import adds sources, while the inbox queue processes jobs. To queue one imported source, submit its ID with `akb inbox add --source-id <source-id>`. Then inspect the job in `akb queue list`. Media acquisition requires an accessible public Reel, your permission and the relevant tools. For captions and cached evidence, pass `--no-download` when running the job. If the post requires you to sign in or was deleted, AKB keeps the source record and reports the access failure. [Processing and download controls](inbox.md#manual-runs-and-continuous-monitoring) · [Media tools](installation.md#media-tools-and-model-verification)

For new videos, send the post's link through the [browser extension](desktop.md), [from your phone](mobile.md), or with `akb inbox add <reel-url>`. If a short Instagram share link leads to a login prompt, use the individual Reel URL when you have it. [Short-link recovery](recovery.md#a-short-link-cannot-be-resolved)

See also [Import saved TikTok videos](tiktok.md).

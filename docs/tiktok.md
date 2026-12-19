# Import saved TikTok videos

AKB imports TikTok video links from an account export you download yourself. The import runs locally and can run offline. It creates source records, so you can decide which videos to process.

## Request your export

1. Sign in to the TikTok account that saved the videos. In the app, open **Profile → Menu → Settings and privacy → Account → Download your data**.
2. Select the information you want to export. If TikTok offers an activity category that includes favorites, select it. Choose **JSON** or **TXT** and submit the request.
3. Return to the same screen and open **Download data** when TikTok says the file is ready. Download it to your computer and keep it in private storage. [TikTok's account export instructions](https://support.tiktok.com/en/account-and-privacy/personalized-ads-and-data/requesting-your-data)

An account export may omit favorites or recent activity. If the data you want is missing, check the available export categories or [capture the individual video links](#capture-new-videos). AKB's format tests use synthetic exports. Compatibility with all regional and account-specific exports has yet to be verified.

## Find a file AKB can read

| Export format | What AKB reads |
| --- | --- |
| JSON | A `Favorite Videos` section at the root or under `Activity` or `Your Activity`. It can contain a list or a `FavoriteVideoList` list. With `--include-liked`, AKB also reads `Like List`, either as a list or under `ItemFavoriteList`. AKB treats a standalone JSON list of link records as favorites. |
| TXT | UTF-8 records with `Link:` and, when present, `Date:` lines, separated by blank lines. Pass the favorites file directly. The TXT importer labels standalone records as favorites. |
| ZIP | A ZIP can be imported without extracting it. AKB reads recognized entries such as `user_data_tiktok.json`, `user_data.json`, `Favorite Videos.txt`, or `favorite_videos.txt`, even inside subfolders. With `--include-liked`, it also reads recognized like-list entries. |

The names above describe the layouts AKB recognizes. TikTok can name or organize exports differently. If a ZIP yields no records, look inside it for a matching JSON section or a text file of favorite video links and pass that file directly. Watch history, other activity records, and media files in the archive are outside this import.

## Import and inspect your sources

Replace the path with the file you downloaded. Use the same AKB workspace for each command.

```text
akb import tiktok --file "user_data_tiktok.json" --dry-run --json
akb import tiktok --file "user_data_tiktok.json" --json
akb sources list --platform tiktok
akb status
```

The preview reports how many distinct sources AKB parsed and counts skipped or duplicate rows. Add `--include-liked` to both commands if you also want likes from a structured JSON export or a supported ZIP. With `--json`, the import reports `created` and `reconciled` counts. It keeps existing decisions and merges links to the same canonical video ID. Unresolved short links can initially appear as separate entries. [Short-link recovery](recovery.md#a-short-link-cannot-be-resolved)

`akb status` shows pending source counts and recent failures across platforms. A bulk import registers sources in that list. The inbox job queue is separate. To process just one imported video with the queue, submit its source ID. Use the job ID returned by the submission:

```text
akb inbox add --source-id <source-id>
akb queue get <job-id>
```

If you intend to download an accessible public video, run `akb queue run --job <job-id>`. Add `--no-download` to use only existing evidence and media. For automatic downloads through the monitor, set explicit download permission first. [Queue and monitor controls](inbox.md#manual-runs-and-continuous-monitoring)

## Media access and troubleshooting

- Video acquisition uses yt-dlp. Frame and audio extraction use FFmpeg. Transcription requires the Whisper filter and a model. Set up the tools you need before processing. [Media setup](installation.md#media-tools-and-model-verification)
- TikTok exports can contain links without captions. An imported link alone may have too little evidence to assess relevance. With authorized media acquisition, AKB can use the transcript and configured OCR to decide what to keep. [Video processing](capture.md#videos-from-instagram-and-tiktok)
- A private, deleted, or restricted video can still have an imported record. AKB fetches media only from accessible public URLs and uses no login credentials or browser cookies. Process media you have permission to retrieve. Keep unavailable entries as references or attach evidence you already have permission to use. TikTok Photo Mode links can be registered, and you can supply the images yourself. [TikTok download settings](https://support.tiktok.com/en/account-and-privacy/account-privacy-settings/video-downloads) · [Attaching images](sources.md#static-images-carousels-and-slideshows)
- If a video link fails to resolve, use the post's full URL if you can open it, or review the recorded reason in `akb queue get <job-id>`. For an unsupported export or a missing favorites section, capture the links individually.

## Capture new videos

- On your phone, share an individual video link to the Telegram bot paired with AKB. If the app offers **Copy link**, paste the link in your bot's chat and send it. [Phone capture](mobile.md)
- In Chrome, Edge, or Brave, open the individual video and use **Send to AKB** on the page or the post's link. [Browser capture](desktop.md)
- From a terminal, use `akb inbox add <video-url>` to queue a link directly.

See also [Import saved Instagram posts and Reels](instagram.md).

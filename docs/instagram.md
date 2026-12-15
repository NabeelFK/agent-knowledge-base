# Instagram import

In Instagram or Meta Accounts Center, open **Your information and permissions** and choose **Export your information** or **Download your information**. Select the Instagram profile, export to the device, choose the Saved category if offered, and request JSON. Set the desired date range, then extract the archive locally. Interface labels and archive layout can vary across account and app versions. [Instagram Help Center](https://help.instagram.com/181231772500920)

Locate `saved_posts.json` and, when provided, `saved_collections.json`. Keep the archive and extracted files in private storage. Give AKB both paths to retain collection memberships. If a vault path is configured, omitting `--posts` searches `99 - System/Imports/Instagram` for the two standard filenames.

```text
akb import instagram --posts /private/saved_posts.json --collections /private/saved_collections.json --dry-run
akb import instagram --posts /private/saved_posts.json --collections /private/saved_collections.json --since 2025-01-01 --until 2026-01-01
```

`--since` includes midnight UTC on the specified date. `--until` excludes midnight UTC on the specified date. Entries without usable timestamps are included in unfiltered imports and omitted when a date bound is active. Post IDs are deduplicated across URL variants, reimports, and collection entries. Collection-only links can become source records. Invalid entries are counted and skipped. An unreadable or invalid JSON document fails the import before writing state.

AKB retains the original export entries locally alongside normalized caption, creator, hashtag, and membership fields. Text repair requires strict decoding and a reduction in common mojibake markers. Correctly decoded Unicode is retained, and normalized text uses NFC.

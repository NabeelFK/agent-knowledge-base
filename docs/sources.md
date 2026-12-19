# Source Adapters and Unified Ingestion

AKB uses a shared, stdlib-only source adapter and unified ingestion layer that separates **offline source registration** from **explicitly authorized network acquisition** and **intelligence processing**.

## Supported source adapters

| Adapter | Platform | URL Registration | Export Import | Short URL Resolve | Public Metadata | Public Video (`yt-dlp`) | Static Images / Slideshows |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `instagram` | `instagram` | Yes (`/reel/`, `/reels/`, `/p/`, `/tv/`, `/share/<code>`, `m.instagram.com`, `instagr.am`) | Yes (`saved_posts.json`, `saved_collections.json`) | Yes (network-gated, `/share/` only) | No | Yes (public Reels, `--use-extractors Instagram`) | Registration / caption / user-supplied `attach-images` |
| `tiktok` | `tiktok` | Yes (`/@user/video/<id>`, `/@user/photo/<id>`, `/v/<id>`, `/t/<code>`, `vm.tiktok.com`, `vt.tiktok.com`) | Yes (JSON, TXT, safe ZIP) | Yes (network-gated) | No | Yes (public videos, `--use-extractors TikTok`; live-verified) | Not downloaded by `yt-dlp`; use `attach-images` |
| `github` | `github` | Yes (`owner/repo`, `/blob/`, `/tree/`, `/issues/`, `/pull/`) | No | No | Yes (public GitHub API; live-verified) | No | No |
| `web` | `web` | Yes (public `http`/`https`, tracking params stripped) | No | No | No | No | No |

## CLI commands

```text
akb sources adapters --json
akb sources detect "https://www.tiktok.com/@creator/video/7106594312292453675" --json
akb sources add "https://github.com/octocat/Hello-World" --dry-run --json
akb sources add "https://github.com/octocat/Hello-World" --json
akb sources resolve <short-link-source-id> --dry-run --json
akb sources acquire <github-source-id> --json
akb sources attach-images <source-id> --file slide1.png --file slide2.jpg --json
akb import tiktok --file user_data_tiktok.json --dry-run --json
akb import tiktok --file user_data_tiktok.json --json
```

- `adapters`, `detect`, `add`, `import`, `attach-images`, and all `--dry-run` commands are strictly offline and make zero network requests.
- `resolve` and `acquire` are explicit network-enabled CLI operations.

## TikTok export formats and captionless sources

- **Officially documented capability**: TikTok's "Download your data" feature (<https://support.tiktok.com/en/account-and-privacy/personalized-ads-and-data/requesting-your-data>) exports account data as JSON or plain text (commonly inside a ZIP archive).
- **Publicly observed JSON/TXT structure**: Community-documented TikTok JSON export layouts (for example, the `Activity -> Favorite Videos` / `FavoriteVideoList` and `Like List` / `ItemFavoriteList` schemas described across public TikTok data-export parsers and user guides) store saved bookmarks with `date`/`Date` (UTC) and `link`/`Link`. Liked videos appear separately under `Like List` and are **not** imported unless `--include-liked` is explicitly passed (tagged `tiktok_liked_export`).
- **Verification boundary**: Official TikTok help documentation establishes export availability and formats (JSON/TXT), not a formal versioned JSON schema; exact field names are based on publicly observed exports and verified with synthetic fixtures. Actual regional/account-specific export compatibility remains unverified until inspected against a real export sample.
- **Captionless sources**: Standard TikTok Favorite Videos exports omit captions and collection folders. AKB stores captionless sources with `availability="registered"` and `evidence_state="insufficient_evidence"` (never marking them irrelevant) so they remain eligible for later local media/transcription/OCR processing (`akb process`).

## Static images, carousels, and slideshows

The upstream `gallery-dl` catalog lists both platforms, and the TikTok extractor has a photo option. AKB has no verified unauthenticated path that constrains the image count, byte budget and downstream destinations for these extractors. Ordered local attachment is available for both platforms. [Supported sites](https://github.com/mikf/gallery-dl/blob/master/docs/supportedsites.md) and [photo extractor configuration](https://github.com/mikf/gallery-dl/blob/master/docs/configuration.rst#extractortiktokphotos)

`yt-dlp` focuses on video/audio streams and does not natively download static Instagram image carousels or TikTok Photo Mode slideshows. Third-party tools such as `gallery-dl` exist for image galleries but frequently require authenticated cookies for Instagram and add an external dependency.

To support image carousels and slideshows safely without cookies or new dependencies, AKB provides an ordered user-supplied image attachment workflow:

```text
akb sources attach-images <source-id> --file slide1.png --file slide2.jpg --json
```

Each file is validated for supported image extensions and PNG/JPEG/WEBP magic bytes (refusing symlinks, junctions, and directories, up to 24 images and 48 MiB aggregate per source), stored in order under `sources/<source-id>/images/` with exclusive-create writes (never silently overwriting existing images, skipping duplicate SHA-256 hashes), and linked to the single existing source record. Running `akb extract` on a source with attached images feeds all ordered images through the existing OCR, visual interpretation, and knowledge synthesis pipeline without video downloading or Whisper initialization.

## Deduplication and conflict-safe reconciliation

- Exact canonical/platform IDs (`instagram-<hex>`, `tiktok-<id>`, `github-<hash>`, `web-<hash>`) reconcile idempotently, preserving original URLs, provenance, captions, collections, and manual decisions.
- Distinct GitHub branches, files, issues, and pull requests produce distinct canonical IDs. Meaningful query parameters are preserved while tracking parameters (`utm_*`, `fbclid`, `igshid`, `igsh`, `is_from_webapp`, etc.) are stripped from canonical identities while retained in `original_urls`.
- Unresolved TikTok short URLs (`tiktok-short-<hash>`) and Instagram share links (`instagram-share-<hash>`) remain separate offline and transactionally reconcile into canonical `tiktok-<id>` and `instagram-<hex>` records upon explicit `akb sources resolve`, migrating collection memberships and non-conflicting manual decisions. If the unresolved source already has any derived `records`, `resource_references`, `visuals`, `reassessment_items`, or workspace artifact directories (`extractions/`, `artifacts/`, `sources/`), or if both sources have conflicting manual relevance decisions, AKB conservatively refuses automatic reconciliation (`reconciliation_conflict`) and preserves both records for owner review.

## Network acquisition security and limitations

- All AKB-controlled HTTP requests validate schemes (`http`/`https`), pinned host allowlists, reject embedded credentials, unexpected ports, non-ASCII IDN hostnames, raw IP literals, private/loopback/link-local/cloud-metadata DNS resolutions, disable proxies (`ProxyHandler({})`), validate redirects hop-by-hop (`NoRedirect()`, max 5 hops), enforce content-type checks, 512 KiB size ceilings, and 15 s timeouts.
- `yt-dlp` is invoked with `--ignore-config --no-plugin-dirs --no-cookies --no-cookies-from-browser --use-extractors <Instagram|TikTok> --retries 0 --socket-timeout 20`.
- **Residual limitations**: Pre-request DNS checks do not eliminate OS/network-level DNS rebinding, and validating the initial URL does not constrain every downstream CDN hop performed inside external `yt-dlp`.

## Permissions and shared entry points

Community integrations can submit the documented capture file format or invoke the local CLI or permission-controlled MCP tools. Source adapter contributors implement `SourceAdapter` and return `NormalizedSource` with a stable ID, canonical URL and original evidence. Pass the adapter explicitly to `detect_url` in contract tests. Built-in adapters are reviewed and registered before the generic Web adapter. See the [capture contract](capture.md) and [MCP tools](mcp.md).

- `sources.register` (offline URL registration only, `akb_register_source` in MCP) and `sources.acquire` (network-gated, direct-CLI-only) are excluded from `disabled`, `read-only`, and `knowledge-editor` profiles.
- Shared ingestion functions in `akb.ingestion` (`register_url`, `import_tiktok`, `resolve_source`, `acquire_source`, `attach_source_images`) provide stable offline/network-separated entry points for the inbox and later capture integrations, without writing directly to SQLite.

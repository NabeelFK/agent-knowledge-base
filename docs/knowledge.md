# Managing knowledge

Use these commands to add your own material, organize sources, track resources, correct decisions and free disk space. Imports, collection edits and reassessment previews work offline. Extraction and reassessment runs need a configured model.

Changes to the vault are opt-in. Add `--write-note` where available, or run `akb sync --write-note` to update notes and generated indexes.

## Set up an Obsidian vault

1. Install [Obsidian](https://obsidian.md/download). Open the vault switcher and create a local vault, or open an existing folder as a vault. Note the full folder path. AKB uses that folder for Markdown notes. [Obsidian vault setup](https://obsidian.md/help/vault)
2. Run `akb setup --only obsidian` with the configuration you normally use. Enter the vault folder and agree to initialize missing AKB folders and templates if you want them. [Setup wizard](setup-wizard.md#re-running-a-single-section)
3. Add a test note, then write the vault notes:

   ```text
   akb add --title "Vault setup test" --text "My first AKB note in Obsidian."
   akb sync --write-note
   ```

   Open the same vault in Obsidian and search for **Vault setup test**. If it is missing, check that `paths.vault` points to the open vault and that both commands used the same workspace. If a Windows file lock prevented a write, close the affected note and run the sync again. [Notes and your edits](#notes-and-your-edits)

## Collections

Use `akb collections import-instagram` to map previously imported Instagram saved folders into knowledge collections. Run it again after another export to add memberships. Mapping keeps the AKB collection ID after a rename. Rerunning the command restores exported memberships that you manually removed. `akb sync --write-note` refreshes **Knowledge collections** in the vault. It links available source notes and shows the state of pending and removed records.

The local MCP agent interface uses separate permissions for collection editing, membership, reassessment planning and local inference. Use the direct CLI to delete a collection. [Agent authorization](permissions.md)

Collections group existing knowledge sources and registered resources for projects or subjects such as Mobile App Development, Marketing, or Photography. Categories and tags describe individual entries. Knowledge interests guide relevance decisions. Imported Instagram folder evidence stays with its source.

```text
akb collections create "Photography" --description "Lighting and portrait references"
akb collections add "Photography" --source <source-id> --resource <resource-id>
akb collections show "Photography" --limit 20 --json
akb collections item --source <source-id>
akb collections rename "Photography" "Portrait practice"
akb collections describe "Portrait practice" --description "Studio exercises"
akb collections remove "Portrait practice" --resource <resource-id>
akb collections delete "Portrait practice" --dry-run
akb collections delete "Portrait practice" --yes
```

Use the stable collection ID or its current name. Names are unique after trimming, Unicode normalization and case folding. A source or resource can appear in several collections, and repeated adds and removes leave one association or none. Repeat `--source` or `--resource` to edit up to 200 memberships together. Use `collections list`, `show` and `item` with `--limit`, `--offset` and `--json` as needed. Use `--description=` to clear a description.

Source members include pending and incomplete imports. Lists show their stored status separately from the completed-knowledge count. After authorized cleanup, a membership can still point to an original source with a removed record. A registry entry that temporarily disappears can likewise remain linked by ID. Deleting a collection removes its metadata and links. Collections work without Obsidian. The vault collection view links to the existing notes.

## Reassess imported sources

Use `akb config topics replace "Vegetable gardening" "Photography"` to change the scope for future processing. Set `intelligence.categories` to your own labels for future extraction. To apply the new scope to existing imports, run `akb reassess plan --stale-scope`, then `akb reassess run --stale-scope --limit 20` if you want to proceed. Both routes preserve original source data and manual decisions.

```text
akb config topics add "Photography" "Education"
akb reassess plan --stale-scope --platform instagram --limit 25 --json
akb reassess run --relevance irrelevant --limit 25
akb reassess history
akb reassess status <run-id> --json
akb reassess resume <run-id>
akb sources list --eligible
akb extract --source-id <source-id> --no-download
```

Use `--source-id`, `--status review`, `--relevance irrelevant`, `--platform`, or `--collection` to narrow the worklist. Collection selection uses its direct source memberships. Plans count matching, eligible, overridden, already current and unknown-scope sources and check text availability for the bounded selection. They run offline and leave the database untouched. Runs require an explicit limit of 1 to 100 sources. By default they skip current-scope decisions and active manual overrides. `--include-current` allows repeats. `--include-overridden` saves a new automated decision while the manual decision, reason and date remain effective.

Reassessment uses the same topic classifier as extraction. It checks captions first and can use bounded transcript or OCR text from the existing evidence file when captions are absent or inconclusive. It does not open attached files, download media, run OCR or transcription, or extract knowledge. Missing text and model failures are reported separately and preserve the prior decision. A newly relevant unfinished source is available through `sources list --eligible` and the existing extraction workflow. Completed knowledge remains available directly through `akb get`. Default search follows effective relevance, and `akb search --relevance irrelevant <words>` includes excluded records.

The history records the scope, model, evidence references, previous and new decisions and worklist outcomes. Earlier decisions without a recorded fingerprint show an unknown scope. A committed outcome is kept if you interrupt a run. Resume processes pending items and reports sources changed since selection. Resume requires the same scope and classifier settings. After a failure, resume any pending items and start a new targeted run for sources whose classification already failed. Inspect `status` or its JSON totals for partial failures and pending sources.

## Import your own material

`akb add --file` also accepts UTF-8 reStructuredText (`.rst`), Org (`.org`) and CSV (`.csv`) as text evidence. AKB stores the original bytes and indexes the text without interpreting directives, formulas or embedded instructions.

```text
akb add --file review-prompt.md --type prompt --tag review
akb add --file settings-screen.png --title "Settings screen" --category design
akb add --text "Prefer one primary button per screen." --source-url https://example.com/post
akb add --url https://github.com/owner/project --type repository
```

| Input | Accepted |
| --- | --- |
| `--file` | UTF-8 `.md`, `.markdown`, `.txt`, `.prompt`, `.rst`, `.org`, and `.csv` up to 512 KiB. PNG, JPEG and WebP images up to 32 MiB |
| `--text` | UTF-8 text up to 512 KiB |
| `--url` | `http` or `https` without embedded credentials |

Optional details are `--type`, `--title`, `--category`, `--tag`, `--creator`, `--source-url` and `--description`. With `--type`, the item also enters the resource registry. A file named `SKILL.md` is registered as a skill automatically.

- AKB copies the original bytes to `<workspace>/library/`, named by content hash. Your own file is never changed.
- The same content always gets the same ID, whatever the filename. Importing it again adds new tags and details instead of creating a second record.
- AKB never opens an imported URL, clones a repository, installs a skill or runs a command. Text that looks like instructions is stored as plain data and flagged for review.
- An import is stored without a model. To run OCR, vision or synthesis on it, ask explicitly with `akb extract --source-id <manual-id>`. Batch extraction always skips imports.

## Resource registry

AKB registers the resources found in every stored record: literal links, shown prompts, named tools, gated offers and your own typed imports.

```text
akb resources list
akb resources list --missing
akb resources list --type repository --source-id <source-id>
akb resources show <resource-id>
```

Types are `prompt`, `skill`, `mcp-server`, `repository`, `library`, `framework`, `tool`, `template`, `documentation`, `design-resource` and `other`.

Three independent states describe each resource.

| State | Values | Meaning |
| --- | --- | --- |
| Availability | `included`, `visible-link`, `local`, `gated`, `missing`, `referenced` | What the source provided |
| Acquisition | `not-acquired`, `requested`, `link-supplied`, `acquired` | What you have obtained |
| Verification | `unverified`, `verified` | Whether you checked it yourself |

AKB never sets `verified`. A link in a caption shows only that the creator wrote it, not that it works or is safe.

Two sources that link the same URL share one resource and keep both references. Matching is conservative: only host case, default ports and, for repository hosts, owner and repository case are ignored. Different paths, queries and schemes stay separate. Gated offers are kept per source, because two creators can use the same keyword for different things.

Correct a wrong detection or record your own check with `update`. Your values are stored beside the detected ones and survive a new extraction. Use `detected` to return to the original value.

```text
akb resources update <resource-id> --type template --name "Starter kit"
akb resources update <resource-id> --verification verified
akb resources update <resource-id> --type detected
```

The type comes from the source's own wording. "Comment PROMPTS" offers a prompt, while "improve your design skills" or "works with any MCP client" names no resource. After an AKB update improves these rules, apply them to the resources you already have.

```text
akb resources reclassify --dry-run
akb resources reclassify --write-note
akb resources unverified
```

`reclassify` reads only stored evidence and uses no AI. It changes the detected type and name and nothing else: IDs, sources, evidence, attachments and your own corrections stay as they are. `unverified` lists repository links that were only read from the screen. Such a link can contain reading errors, so AKB does not register it. Check it yourself, then register it.

### Resource notes

With a vault, some resources also get a note of their own.

| Resource | Folder |
| --- | --- |
| Prompts shown in full or supplied by you | `02 - Prompts` |
| Skills you supplied | `03 - Agent Skills` |
| MCP servers you supplied | `04 - MCP Servers` |
| Repositories that a source links to | `05 - GitHub Repositories` |
| Other material you supplied | `06 - Resources/Tools` |

Each note says whether AKB holds the material or only a link. A gated or merely mentioned resource gets no note, because AKB does not have it. You can move, rename and extend these notes. AKB updates only its own section. It never installs, opens or runs what a note describes.

## Missing and gated resources

When a creator offers something for a comment, a message or a visit to their profile, AKB records the offer, its wording, the keyword and the creator. It never comments, sends messages or signs in, and never guesses the missing content.

`akb resources list --missing` shows what is open. In Obsidian, `06 - Resources/Missing and gated resources.md` lists the same items and `06 - Resources/Resource registry.md` lists every resource. Vaults from earlier versions kept them in `07 - Pending DM Requests` and `06 - Tools and Resources`. AKB moves each file once, with your edits, and removes the old folder only if it is empty.

After you obtain one yourself, attach it.

```text
akb resources update <resource-id> --acquisition requested
akb resources attach <resource-id> --file received-prompt.md --method "creator message"
akb resources attach <resource-id> --url https://example.com/template
akb resources detach <attachment-id>
```

A file marks the resource as `acquired`. A link marks it as `link-supplied`, and it stays on the missing list until you attach the content or correct its state. The original offer, its evidence and the attachment date remain visible. Detaching removes the link between the two and keeps the stored file.

## Correct a relevance decision

```text
akb relevance show <source-id>
akb relevance relevant <source-id> --reason "Covers onboarding design"
akb relevance irrelevant <source-id>
akb relevance review <source-id>
akb relevance clear <source-id>
```

Your decision is stored separately from the automated one, with its date and reason. Earlier decisions stay in the database.

| Decision | Effect |
| --- | --- |
| `relevant` | The next `akb extract` processes the source and skips the relevance check. Text that is not clearly sufficient is used as it is. If it holds nothing that can be quoted, AKB gets the video when downloads are permitted |
| `irrelevant` | The source is skipped, and its resources leave the lists. Its note gets a notice. Nothing is deleted |
| `review` | Batches skip the source until you decide |
| `clear` | The automated outcome applies again |

## What makes a record complete

A finished record needs content that AKB can quote from the source. Takeaways that a model wrote are never enough, whichever provider wrote them. A takeaway that shares almost no wording with the evidence it cites moves to the suggestions, which are labelled as AKB's own. This comparison works for English evidence only. Without quotable content the source stays `incomplete` with the flag `no_sufficient_grounded_knowledge`.

## Process a source again

```text
akb extract --source-id <source-id> --reprocess --no-download --write-note
akb extract --source-id <source-id> --reprocess --fresh --no-download
akb extract --limit 5 --retry-errors --no-download
```

`--reprocess` reuses every checkpoint that still matches its input and settings, so it is fast and gives the same result unless something changed. `--fresh` repeats the model requests and still reuses media, speech and OCR results.

If the result differs, the earlier record moves to `extractions/<source-id>/history/`. If a run fails, the finished record stays in place. Notes, resources and frames are updated rather than duplicated.

## Retained frames

For video sources, AKB keeps a few full-quality frames that show an interface, code, a prompt, a link or a text slide. It reuses the OCR results to skip presenter shots, subtitles and repeated screens. Notes embed the frames with their timestamp, frame ID and reason.

Where a source describes an interaction, up to three consecutive states may be kept in order. A still frame shows one moment. It is not evidence of timing, easing or motion.

```text
akb visuals list <source-id>
akb visuals verify <visual-id>
akb visuals reject <visual-id>
akb visuals reset <visual-id>
```

A rejected frame disappears from the note. Your review survives reprocessing. Set the limit with `[visuals].max_per_source`. The default is 6, and 0 turns retention off.

Selection depends on recognized text. Without OCR, AKB follows picture changes measured by FFmpeg and prefers settled screens away from the opening and closing seconds. Only frames with an accepted visual observation are kept, and a purely graphical screen with little text can be missed.

## Notes and your edits

Generated content sits between `%% akb:begin %%` and `%% akb:end … %%`. Obsidian hides both markers.

- Write above or below the markers. AKB never changes that text.
- If you edit inside them, AKB leaves the whole note alone from then on and reports it as kept.
- If you edit the properties, AKB keeps yours and still updates the body.
- A new note is named after its title, such as `Fast menu animations.md`. If that name is taken, AKB adds a number. The `source_id` property identifies the note.
- Move or rename a note freely. AKB finds it by its source ID. Existing notes keep their names.
- Automatic updates leave notes created before these markers existed in place. Preview the guided migration with `akb setup migrate-notes --dry-run`. [Migrating older notes](setup-wizard.md#guided-migration-for-legacy-pre-marker-obsidian-notes)

Routine note updates and workspace cleanup leave notes in place. The separately confirmed [Telegram removal command](telegram.md#remove-everything-that-came-from-telegram) can remove untouched generated notes for sources added only through Telegram.

## Free disk space

Nothing is removed automatically, and by default every category is kept. Downloaded video is the exception: it is discarded after its frames and audio are extracted unless `[retention].video` says otherwise.

```text
akb clean --remove frames --remove audio --dry-run
akb clean --remove frames --source-id <source-id> --yes
akb clean --policy --dry-run
```

`--dry-run` previews and `--yes` removes. One of them is required. `--policy` applies the periods in `[retention]`, counted from the day a source was finished. Plain `akb clean` still removes only interrupted staging directories.

| Category | Removed when requested | Effect afterwards |
| --- | --- | --- |
| `video` | Kept video of finished sources | Extracting frames again needs a new download |
| `audio` | WAV files of finished sources | The saved transcript is reused. A new transcription needs a new download |
| `frames` | Sampled frames of finished sources | Saved OCR text, observations and retained frames are reused. New OCR needs a new download |
| `checkpoints` | Saved model, OCR and speech responses | The next `--reprocess` repeats those steps |
| `visuals` | Rejected or replaced frames | None for notes. Frames in use are never removed |
| `evidence`, `knowledge` | Only for sources you marked irrelevant | The source starts over if you clear the decision |

Cleanup only removes files that match AKB's own names inside the workspace and does not follow links. It never touches the vault, the library, attached resources or manual imports. Frames are kept until a record has gone through visual selection and its retained frames exist on disk, so reprocess older sources first. A source whose media was cleaned still counts as processed, and AKB does not download it again on its own.

## Rebuild derived data

`akb sync` rebuilds the record list, the registry and the search index from the stored records. Run it once after upgrading, or after an interrupted command. `akb index status` shows whether it is needed. [Search and retrieval](search.md) Running it again changes nothing.

It keeps your decisions, attachments, corrections and reviews. These exist only in the database, so include it in your backups. [Backup and migration](migration.md)

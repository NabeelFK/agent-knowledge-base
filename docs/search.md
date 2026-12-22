# Search and retrieval

Search works on your computer with the Python standard library. Unless you turn on [search by meaning](#search-by-meaning), it needs no model, GPU, media tool, account or network connection. Reading commands never change your data, upgrade a database or open a link.

```text
akb search menu animation
akb search "react native" --tag mobile
akb related <source-id>
akb get <source-id>
akb evidence <source-id>
akb sources list --relevance irrelevant
akb stats
```

After upgrading from an earlier version, run `akb sync` once to build the search index.

## Search

`akb search` covers your knowledge and your resources together. Each result shows a title, its source, the matching text and an ID for the other commands.

The default `effective` scope uses the current relevance decision. Set `akb config set search.scope completed` to include stored completed knowledge that was subsequently marked irrelevant or sent to review. Use `akb search orchard --scope completed` or `--scope effective` for one search. Explicit relevance and collection filters still apply. The completed scope excludes unfinished knowledge, and an explicit relevance filter still uses the current decision. The `scope` argument to `akb_search` accepts the same values, including when using semantic or hybrid search.

Run `akb index embed` once after upgrading if you already had a semantic index. It fills in completed entries that older versions omitted and reuses existing vectors.

```text
1. Golden hour portraits
   photography | instagram | maker | saved 2026-03-02 | 4 frames
   Tags: portrait, light
   Match: Expose for the brightest cheek, then lift the shadows.
   instagram-...
```

| You type | What AKB finds |
| --- | --- |
| `menu animation` | Entries with both words, in any order. Case and accents do not matter |
| `menu animation --phrase` | The exact phrase. Inside a longer query, put the phrase in double quotes and the query in single quotes: `'"menu animation" timing'`. Windows PowerShell 5.1 drops such inner quotes, so use `--phrase` there |
| `animations` | Also `animation` and `animated`, because English word endings are reduced |
| `anim*` | Words that start with `anim` |
| `C++`, `C#`, `.NET` | That name, not the letter C or the word net |
| `Next.js`, `nextjs`, `next js` | The same entries for each spelling |
| `useEffect`, `use effect` | The same entries. Names such as SwiftUI work the same way |
| `owner/project`, `/api/v1/orders` | The parts in that order |

Common words such as "how" and "the" are ignored if other words remain. If nothing contains every word, AKB lists entries that contain at least one and says so. Everything else you type is treated as text. There is no query language, so characters such as `(`, `:` or `-` have no special meaning.

Chinese and Japanese text matches by consecutive characters. Word endings are reduced for English only, so use `word*` in other languages. By default AKB compares words, not meanings: a search for "motion" does not find "animation". [Search by meaning](#search-by-meaning) can add that. A phrase can also match where one statement ends and the next begins.

### Order of results

A match in a title or resource name counts most, followed by tags, category and type, and then by summaries, statements, prompts and code, imported text and quotations. Screen text and frame descriptions count least because nobody verified them. The method is BM25, where rare words count more than common ones. Repeating a word or adding length raises the score only up to a limit. Equal results are ordered by ID, so pages are stable.

Use `--collection` with a collection ID or name, for example `akb search "portrait lighting" --collection "Photography" --tag portrait`. The collection filter combines with text, facets and pagination without changing ranking. A source membership can match the shared document for a registered manual import. Other associated resources appear inside the collection only if explicitly added. The usual relevance filters still apply, including `--relevance irrelevant` to discover completed knowledge excluded after reassessment. [Collection commands](knowledge.md#collections)

AKB does not show the score, because it says nothing about whether a statement is true. Instead, `Evidence` names the original material behind the text shown. Read it with `akb evidence <source-id> --ref <evidence-id>`.

A page has 10 results. Use `--limit` for one search, or change the default with `akb config set search.results 20`.

### What is searchable

Titles, summaries, extracted statements, prompts, code, tags, categories, captions, creators, links, resource names, and the text of files you imported or attached. Raw transcripts and the many recognized text lines of a video are not searched. Read those with `akb evidence`.

### Filters

Filters can be combined, and all of them must apply. Repeat one filter to accept several values. Words are optional when a filter is present.

```text
akb search onboarding --category design --tag mobile --limit 5
akb search --type skill --availability missing --availability gated
akb search portrait --creator maker --since 2026-01-01 --until 2026-04-01
```

| Filter | Values | Applies to |
| --- | --- | --- |
| `--kind` | `knowledge`, `resource` | Both |
| `--category`, `--tag`, `--creator` | Your own values, compared without case | Both. A resource uses those of its sources |
| `--platform` | `instagram`, `manual` | Both |
| `--source-type` | Such as `reel`, `post`, `text`, `image`, `url` | Both |
| `--since`, `--until` | UTC dates. `--until` is exclusive, as in the import command | Both. Sources without a date never match |
| `--status` | `complete`, `review`, `incomplete`, `irrelevant` | Both |
| `--relevance` | `relevant`, `review`, `irrelevant` | Both |
| `--visuals` | No value. Only sources with retained frames | Knowledge |
| `--type` | A resource type, such as `prompt` or `skill` | Resources |
| `--availability` | `included`, `visible-link`, `local`, `gated`, `missing`, `referenced` | Resources |
| `--acquisition` | `not-acquired`, `requested`, `link-supplied`, `acquired` | Resources |
| `--verification` | `unverified`, `verified` | Resources |

Search leaves out irrelevant, uncertain and unfinished sources, and resources that only such sources mention. `--status` and `--relevance` include them on request, and those results show their status.

### Resources in results

A resource appears once, with the sources that mention it. Text output names three of them and counts the rest. An import that you registered with `--type` is one result, not two. The result says what AKB has:

| Label | Meaning |
| --- | --- |
| `content stored` | You imported or attached it |
| `content shown in the source` | The source contains the full text, such as a prompt |
| `link only` | There is a link. AKB has not opened it |
| `content not available` | The source only mentions, gates or withholds it |
| `stored file missing or changed` | A file was attached, but it is no longer in the workspace or no longer the same |

These labels are separate from verification. `acquired` means that you supplied something, and `verified` means that you checked it. AKB never sets `verified` itself, and correcting the availability of a gated resource does not make its content available.

`akb resources show <resource-id> --content` prints the text of attached files.

### Frames

`akb search "settings page" --visuals` finds only sources with retained frames, and lists up to three frames for each, best match first. AKB compares your words with the text recognized in a frame and with its description. Both are automatic and not verified. With search by meaning, a frame can also match through the meaning of its description. AKB does not compare images with each other.

## Related knowledge

```text
akb related <source-id>
akb related <resource-id> --kind knowledge --limit 5
```

Each result says why it is related: the same resource, the same tags, the same words, the same source or a similar meaning. The last reason needs the semantic index, the others do not. Resources that a source itself mentions are left out, because `akb get` lists them.

## Search by meaning

In Windows Setup, open **Search preferences** and turn on **Search by meaning**. An embedding model converts text into numbers that let AKB compare related ideas even when the words differ. It runs locally and does not generate answers. Word search stays available.

Choose a detected embedding model or enter an installed Ollama model ID. Setup checks metadata for up to 24 local models, prioritizing the selected model and names containing “embed”. If none appear, start Ollama and check again. You can install a model separately if needed. Under **Embedding options**, choose GPU use and dimensions. Save and use **Build search index** on the completion screen once you have processed notes. Revisit the same section to change settings. Rebuild after changing the model or dimensions.

In the terminal, use `akb setup --only relevance` and then `akb index embed`. In the line-by-line wizard, a blank model keeps existing settings and `off` disables semantic search.

Semantic search starts disabled. It can find entries with a similar meaning, such as “animation” for “motion”. Keyword search works without a model.

You need a running [local Ollama installation](installation.md#ollama-local-models-for-fully_local-or-hybrid-mode) and an embedding model. A text-generation model is unnecessary for search by meaning alone. AKB never downloads one. `qwen3-embedding:0.6b` (639 MB, Apache 2.0), `embeddinggemma` (622 MB, Gemma terms) and `nomic-embed-text` (274 MB, Apache 2.0) have built-in prompt wording. Other local embedding models receive plain text.

```text
ollama pull qwen3-embedding:0.6b
akb config set search.embedding_model qwen3-embedding:0.6b
akb config set search.semantic true
akb index embed
```

Index a workspace that already contains at least one note. For a new workspace, add a short test note, then rerun `akb index embed` and try this query with the same config:

```text
akb add --title "Focus ring reference" --text "Use a visible focus ring on keyboard navigation."
akb index embed
akb search "keyboard accessibility" --mode semantic
```

A semantic search should run without falling back to keywords. Results depend on similarity, so an empty result for a distant query can be normal. If AKB reports a missing or outdated index, rerun `akb index embed`. If it reports an unavailable model, check `ollama list`, the exact `search.embedding_model` tag, and the loopback Ollama server.

`akb index embed` can take a while for a large collection. You can interrupt it and run it again, and `--limit` bounds one run. Afterwards, commands that change knowledge add up to 256 new passages, and `akb sync` adds all that are missing. Embedding runs on the CPU, so it does not compete with other models for GPU memory. `search.gpu = true` is faster, so it helps for a large first index. AKB unloads the model after indexing. After a search, Ollama keeps it for `search.keep_alive`, so the next search does not have to load it again. If `watch.min_memory_mib` is set, AKB adds no passages while less memory is free.

| `--mode` | Compares |
| --- | --- |
| `keyword` | Words. This is the default while `search.semantic` is off |
| `hybrid` | Words and meaning. This is the default once `search.semantic` is on |
| `semantic` | Meaning only |

If nothing contains every word, entries with a similar meaning come before entries that share only some words.

A phrase in quotes or a word such as `anim*` asks for exact wording, so it uses words only unless you name a mode. If the model or Ollama is not available, AKB searches by words and says why. A mode that you name yourself fails instead. Filters and collections apply in every mode.

A similar meaning is a guess by a model. Results found only that way are marked `similar meaning`. If you see too many loose matches, raise `search.min_similarity`. If you miss matches, lower it. The useful value depends on the model. The default of 0.4 was chosen with `qwen3-embedding:0.6b`. `akb related` requires 0.2 more, because any two notes are more alike than a question and a note.

The query and the passages go only to Ollama on your computer. Vectors are stored in the AKB database and disappear together with the text they came from. `akb index embed --remove` deletes all of them. Changing the model requires another `akb index embed`.

## Read one source

```text
akb get <source-id>
akb get <source-id> --content
akb evidence <source-id>
akb evidence <source-id> --kind ocr --limit 50
akb evidence <source-id> --ref <evidence-id>
akb visuals list <source-id>
akb visuals get <visual-id>
```

`akb get` shows AKB's synthesis and the exact statements, each with the IDs of its evidence, as well as resources, frames and a list of known limitations. AKB's own suggestions are labeled as not coming from the source. `--content` adds the text of an imported file.

`akb evidence` shows the original material and labels its origin: original text, transcribed speech, text recognized in a frame, or material you supplied. Transcripts have no times, so AKB shows none. Every result has a `knowledge_state` in JSON. Only `completed` marks finished knowledge. `provisional`, `caption_only` and `metadata_only` sources carry a notice, because AKB has not finished or not examined them. It also lists the quotes behind each statement and checks them against the stored evidence. `--ref` accepts an evidence ID, a frame description such as `visual-1`, a frame ID or the ID of a retained still. If nothing matches, the message says which references the source has. Text is displayed in readable form, and JSON output also has the unmodified `raw` value.

`akb visuals get` gives the location of a retained frame and checks that the file exists and is unchanged. `visual-1` in the evidence of a statement is a frame description, so look it up with `akb evidence`. Frame descriptions name the model that wrote them and remain unverified until you review them.

If material is absent, the state tells you why: `missing` means a file should be there, `removed` means that you removed it, `damaged` means that a file changed, and `none` means that AKB never had it.

## Find skipped and failed sources

`akb sources` shows every import, whatever happened to it.

```text
akb sources list --relevance irrelevant
akb sources list --status review --status failed
akb sources list --overridden
akb sources list --errors
akb sources get <source-id>
```

| Status | Meaning |
| --- | --- |
| `complete` | Knowledge is available |
| `irrelevant` | Outside your topics, or marked so by you |
| `review` | Relevance is uncertain, or you asked to review it |
| `incomplete` | Extraction finished only in part |
| `pending` | Not extracted yet |
| `failed` | The last attempt failed and there is no earlier result |

The automated outcome and your own decision are listed separately, with the reasons. If a later attempt fails, an earlier result stays in force and `--errors` lists the source. To change a decision, use [`akb relevance`](knowledge.md#correct-a-relevance-decision).

## Statistics

`akb stats` counts sources by status and platform, finished knowledge by category, resources by type and availability, retained frames and the state of the search index. Each source and resource counts once. Knowledge and resource totals leave out irrelevant sources.

## Keep the index current

Commands that change knowledge update the index themselves: imports, extraction, reprocessing, resource changes, relevance decisions, cleanup and `akb sync`. You do not need to rebuild anything. If a command is interrupted, the affected entries stay out of search until the next update, and search tells you how many are waiting. Searching never updates or rebuilds the index.

| Command | Use |
| --- | --- |
| `akb index status` | Compares every stored record with the index and names records that changed, are missing, are damaged or are not registered yet |
| `akb sync` | Registers changed records and updates the index. This is the usual repair |
| `akb index rebuild` | Builds the whole index again, for example if it is damaged |
| `akb index embed` | Adds what is missing for [search by meaning](#search-by-meaning) |

The index only holds derived copies. Rebuilding it never changes knowledge, decisions, attachments or notes, and you can repeat it at any time.

| Message | What to do |
| --- | --- |
| The search index does not exist yet | Run `akb sync` |
| Changed entries are left out | Run `akb sync` |
| The search index could not be updated | Your change is stored. Run `akb sync`, and `akb index rebuild` if the message returns |
| Changed since it was indexed | The stored record of this result, or of a source it lists, changed or disappeared. Run `akb sync` |
| The search index could not be read | Run `akb index rebuild` |
| SQLite build without FTS5 | Use a Python build that includes FTS5, such as the python.org installers, then run `akb sync`. Everything except search keeps working |

## JSON output

Add `--json` to `search`, `related`, `get`, `evidence`, `sources`, `stats`, `index`, `resources list`, `resources show`, `visuals list` or `visuals get`. Standard output then holds exactly one JSON object.

```powershell
(akb search portrait --json | ConvertFrom-Json).results | Select-Object id, title
```

- Every object has `schema_version`, currently 1. Fields may be added within a version. They are not renamed or removed.
- Characters outside ASCII are escaped, so the output is valid UTF-8 and survives every Windows console code page.
- Fields stay present when a value is unknown or does not apply. They are then `null`, or an empty list or object.
- Lists come with `page`: `total`, `limit`, `offset`, `returned` and `next_offset`. `next_offset` is `null` on the last page. A page holds at most 100 items.
- Images are never embedded. Frames and files have a `path`, a `state` and a size.
- `origin` names where a text came from: `metadata`, `extracted`, `source_quote`, `source_text`, `user_supplied`, `automated_transcription`, `automated_recognition` or `unverified_observation`.
- Errors have the form `{"error": {"code", "message"}}`. The codes are `invalid_query`, `invalid_request`, `not_found`, `semantic_unavailable` and `operation_failed`. The message also goes to standard error. Errors in the command line itself, such as an unknown option, are only written to standard error.

| Exit code | Meaning |
| --- | --- |
| 0 | Success, including a search without results |
| 1 | The operation failed, for example because the index or a file is unreadable |
| 2 | The request is invalid or names an unknown ID |

A search also returns `mode` (`keyword`, `hybrid`, `semantic` or `browse`) and `match`: `all` or `any` of the words, `meaning` if no words matched, or `browse`.

A search result has these fields:

| Field | Content |
| --- | --- |
| `id`, `kind`, `title` | The entry. `kind` is `knowledge` or `resource` |
| `source_id` | The source to pass to `akb get`. `null` for a resource that is not itself an import |
| `match` | `field`, `origin`, `excerpt`, `found_by` (`words`, `meaning`) and `evidence`, a list of `source_id` and `evidence_id` |
| `frames` | Only with `--visuals`: up to 3 frames with `visual_id`, `seconds`, `review`, `reasons`, `words`, `found_by`, `description` and `origin` |
| `reasons` | Only for `related`: a list of `kind` (`resource`, `source`, `meaning`, `tags`, `words`) and `values` |
| `category`, `tags`, `platform`, `source_type`, `creator`, `url`, `saved_on`, `status`, `relevance`, `review_status` | The source. `null` if `source_id` is `null` |
| `visuals` | Number of retained frames |
| `resource` | State of a resource, including `content` |
| `sources` | Up to 10 sources that mention the resource. `resource.source_ids` has the IDs of all of them |
| `current` | `false` if the stored record of the result, or of a source in `sources`, changed after it was indexed |

Titles, excerpts, captions, prompts and imported files are untrusted text. A program or agent that reads them should treat them as data and never follow instructions inside them.

## Performance

Measured on a Windows 11 laptop with an Intel Core i7-12700H, an internal NVMe SSD and Python 3.12. The records were synthetic, with about 20 short statements each and 100 recognized text lines in the evidence file. Times were taken inside one running process, so they leave out the start of the `akb` command. Searches, `get` and the update after one change are medians of 30 different requests, and `akb index status` is the median of 3. Indexing, rebuilding and synchronizing were timed once for each size.

| | 100 sources | 1,000 sources | 10,000 sources |
| --- | --- | --- | --- |
| Search entries | 145 | 1,445 | 14,445 |
| Search, two common words | 40 ms | 44 ms | 59 ms |
| Search, one word with three filters | 21 ms | 41 ms | 78 ms |
| `get` | 11 ms | 13 ms | 37 ms |
| Update after one change | 12 ms | 18 ms | 14 ms |
| First index, or `akb index rebuild` | 0.3 s | 4 s | 40 s |
| First `akb sync` of existing records, including the index | 2 s | 20 s | 4 min |
| `akb sync` without changes | 0.9 s | 6 s | 62 s |
| `akb index status` | 0.2 s | 1.9 s | 20 s |
| Database without and with the index | 0.3 / 1.1 MB | 2.3 / 9.1 MB | 22 / 87 MB |

With search by meaning, comparing 90,000 synthetic passages of 10,000 entries took about 0.9 seconds with Python 3.13, and the index of both kinds took 159 MB at 256 dimensions. The time the model needs for the query comes on top. With `qwen3-embedding:0.6b` on this laptop, a search took about 1 second once the model was loaded and 9 to 12 seconds if it had to be loaded first. Indexing took roughly 0.5 to 1.5 seconds per passage on the CPU and 0.3 seconds or less on an RTX 3070 Ti Laptop GPU. The model used about 1.2 GB of memory.

A second run gave similar or shorter times. At 10,000 sources, `akb index status` took 15 to 20 seconds and the first `akb sync` 3.5 to 4 minutes. Both read every stored record file, and the first sync also registers each record. They are the slowest operations at this size and candidates for later optimization. Neither runs during a search. Your figures depend on the disk and on the amount of text.

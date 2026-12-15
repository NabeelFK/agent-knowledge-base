# Architecture

1. The Instagram importer reads local JSON and builds one record per case-sensitive shortcode. Query strings and fragments are stripped from canonical fetch URLs. Original URL strings and entries are retained in the local record.
2. SQLite stores normalized and original payloads, collection metadata, processing state, attempt counts, eligibility, and artifact locations. Reimports add evidence and memberships while retaining processing state.
3. A single processing command owns a workspace lock. It claims up to the requested limit. Interrupted work resumes the claimed attempt on the next invocation. Staging directories are private transient work areas. A completed directory is renamed into the artifacts directory before SQLite records completion. If interruption occurs between publication and the database update, the next run can adopt the published directory.
4. Caption-only mode records evidence locally. Reel media mode retrieves one video, samples the video stream, and extracts the first audio stream. Transcription uses the configured Whisper model when audio exists. Non-Reel imports produce metadata only.
5. A successful package contains `source.json`, optional `audio.wav`, optional `transcript.txt`, and for media runs `frames.json` with PNG paths under `frames/`. The frame index stores integer PTS and a rational time base for the sampled timeline, relative to the start of video. FFmpeg may select the nearest available picture for a sample. The transcript preserves original UTF-8 bytes. Downloaded video is removed with staging on ordinary completion or failure.

Attempts run sequentially. Transient network failures are retried on a later invocation after exponential backoff, with at most three attempts per queue cycle. Rate-limit responses stop the batch and set a workspace-wide minimum 15-minute cooldown. Access failures and processing errors are terminal. Use `akb status` for failure codes and `akb retry <source-id>` to start a new cycle after manual review. `akb clean` removes staging directories marked as AKB-created while no processor is active. Inspect any older unmarked staging directories manually.

Source records are snapshots of the extraction inputs. A later import can update the database record independently. Identical run settings and source media keep filenames, sampling, and the artifact schema stable. Transcription output may vary across model and FFmpeg versions or hardware.

## Local intelligence

`akb extract` takes the same workspace lock as `akb process` and selects imported SQLite records independently of their media processing state. A first model request names the caption subject and the matching topic from `intelligence.scope`. Sources outside every topic stop there as irrelevant, and very short captions go to review instead. A second request distinguishes sufficient captions, required media, uncertain relevance, and unavailable resources. A labeled caption list skips that request. If the two checks disagree, the source goes to review without retrieving media. Live retrieval requires a grounded decision for relevant Reel media. `--no-download` restricts that path to cached media.

Full-resolution FFmpeg frames remain on disk. Exact PNG duplicates share a representative while retaining each timestamp. OCR reuses one PaddleOCR engine for a frame batch. Vision sees a bounded sample if the caption indicates that visual context is needed or no OCR text was recovered. OCR and Ollama requests run sequentially.

Each `extractions/<source-id>/` directory has atomic checkpoints for routing, OCR, individual vision responses, and bounded synthesis chunks. AKB saves raw evidence before synthesis. `knowledge.json` marks a completed or irrelevant source. `review.json` holds uncertain and incomplete records. A targeted retry or `--retry-errors` can resume a matching checkpoint. A complete source reuses its snapshot and can publish a missing note.

The version 2 raw evidence preserves original captions, transcript text, OCR confidences and polygons, and frame timestamps. Derived line groups retain links to their parent evidence. The transcript has no segment timestamps. `candidates.json` preserves potentially valuable excerpts outside the model's evidence budget. `knowledge.json` stores validated source-scoped statements, resource availability, and review flags. Offsets map normalized display text to its original source span. Direct visual observations retain frame IDs and review status. Long excerpts are split at list items and blank lines. A sentence that depends on the previous one carries that sentence as context. Restatements across the caption and speech are merged unless a number or negation differs. OCR text never supports a claim or recommendation directly and appears as on-screen text to verify. Titles must use terms found in the source. Grounding checks the source wording. Assessing the creator's claims and the visual interpretation still requires review.

Obsidian renders the structured record as a categorized note with readable excerpts, dedicated literal blocks, and local evidence links. Source isolation checks can use `scripts/isolation_audit.py` to compare vault content hashes and explicitly named database files. The inventory skips symlinks, junctions and known volatile Obsidian workspace/cache paths, and reports added, removed, and modified paths.

## Modules

| Module in `src/akb/` | Responsibility |
| --- | --- |
| `cli.py`, `config.py` | Commands and validated TOML or environment settings |
| `importers/instagram.py`, `storage.py` | Export parsing, SQLite state, workspace lock |
| `processing.py`, `media.py`, `models.py` | Bounded media work, subprocess safety, Whisper model verification |
| `intelligence/pipeline.py` | Routing, checkpoints, synthesis, final status |
| `intelligence/ollama.py`, `ocr.py`, `ocr_worker.py` | Loopback model client and isolated OCR process |
| `intelligence/preparation.py`, `spans.py` | Frame selection, evidence grouping, text and offset handling |
| `intelligence/candidates.py` | Literal URLs, code, commands, prompts and gates found without a model |
| `intelligence/evidence.py` | Schemas, prompts, grounding and deduplication |
| `intelligence/presentation.py` | Titles and Obsidian rendering |

## Design rules

- Every published excerpt is an exact span of the stored evidence. Prompts, code and URLs are never generated.
- Relevance is decided before any media retrieval. Uncertain sources never trigger a download.
- On-screen text and visual observations stay separate and marked for review.
- Originals, existing notes and completed records are not overwritten.
- The base package has no runtime dependencies. OCR runs in a separately configured interpreter.

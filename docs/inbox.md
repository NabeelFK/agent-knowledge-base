# Inbox and processing queue

Add something now and let AKB process it later. The inbox records what you submitted. The queue holds the work and remembers its progress, so an interruption does not lose it. Both live in the workspace database and need no extra service.

- [Everyday use](#everyday-use)
- [Manual runs and continuous monitoring](#manual-runs-and-continuous-monitoring)
- [How jobs are chosen](#how-jobs-are-chosen)
- [What is reused](#what-is-reused)
- [Limitations](#limitations)
- [Capture from other devices](capture.md)
- [Fix blocked, failed or interrupted work](recovery.md)

## Everyday use

Add material. This works offline and never downloads or processes anything by itself.

```text
akb inbox add https://github.com/owner/repo --collection "Refs" --note "Review later"
akb inbox add --file notes.md
akb inbox add --text "Spring duration 280ms" --title "Spring timing" --priority 75
akb inbox list
```

Then process it in one of two ways:

```text
akb queue run --limit 3 --no-download --write-note
akb queue watch --write-note
```

Check progress and find the result:

```text
akb queue status
akb queue plan
akb search spring
```

To process finished material again, add it with `--reprocess`. Earlier knowledge stays in place until the new result is complete. `akb inbox add --source-id <id> --reassess` only reviews relevance, using stored captions and evidence.

## Submissions

A submission is a URL, a file, text, or a reference to an existing source. Each one keeps its own note, collection and origin, even when the content is already known.

Files must be UTF-8 `.txt`, `.md` or `.markdown`, or `.png`, `.jpg`, `.jpeg` or `.webp` images. AKB copies the file into the workspace and checks its hash before processing. Your original file is not changed. Links and executables are refused.

The reply names one of three actions:

| `job_action` | Meaning |
| --- | --- |
| `created_job` | New work is queued |
| `reused_active_job` | The same source already has a waiting or running job of this kind |
| `already_completed` | An earlier job settled the source: knowledge, `irrelevant`, or your irrelevant decision. A job that ended with `needs_review` or `incomplete` does not count, so a new submission queues new work. Use `--reprocess` to run a settled source again |

### One source, one identity

The same file content, text or canonical URL always maps to the same source. A short link such as `vm.tiktok.com/...` or `instagram.com/share/...` starts with its own identity, because AKB does not contact the network when you add it. `akb sources resolve <source-id>` looks up the real address. The jobs, attempts, checkpoints, submissions, collections and relevance decisions of the short link then move to the canonical source. Adding the same short link later finds that source.

AKB refuses to combine two sources if the result would be ambiguous: both have an active job of the same kind, their relevance decisions conflict, the short link already has knowledge, or one of them has an uncertain outcome. [Resolve an identity conflict](recovery.md#a-short-link-cannot-be-resolved)

## Job states

| State | Meaning | What happens next |
| --- | --- | --- |
| `queued` | Waiting for a run | Runs by priority |
| `running` | A worker holds the job | Finishes, or its lease expires |
| `retry_wait` | An attempt failed in a way that can pass | Runs again after a delay |
| `deferred` | Waiting for a later time | Runs when eligible |
| `paused` | You paused it | `akb queue resume <job-id>` |
| `blocked` | Needs a decision from you | [Recovery](recovery.md) |
| `failed` | Attempts are used up, or the problem is permanent | Fix the cause, then `akb queue retry <job-id>` |
| `canceled` | You canceled it | `akb queue retry <job-id>` if you change your mind |
| `completed` | Finished | See the outcome |

A completed job can still report that the source was irrelevant, needs review, or refers to missing resources. `completed` means that the work finished, and `outcome_summary` says what it found.

```text
akb queue list --state failed
akb queue priority <job-id> 90
akb queue pause <job-id>
akb queue cancel <job-id>
```

Canceling a running job asks the worker to stop at the next safe point. Knowledge that was already published stays.

## Manual runs and continuous monitoring

| | `akb queue run` | `akb queue watch` |
| --- | --- | --- |
| Runs | A limited batch, then exits | Until you stop it or a limit is reached |
| New submissions | Not waited for | Picked up at the next poll |
| External providers | With invocation-scoped `--authorize-external` or exact route grants | Local by default. External routes require the owner's unattended setting and dispatch limits |
| Media downloads | Allowed unless you pass `--no-download` | With `--allow-download`, or when `media.automatic_download` is on and the session has no `--no-download` |
| Resource thresholds and processing window | Not applied | Applied |

Both process one job at a time. Only one worker can process jobs in a workspace at once. You can register the monitor to run at login with `akb service install`. [Login startup and tray](service-and-tray.md)

### Foreground continuous monitoring

```text
akb queue watch --dry-run
akb queue watch --max-jobs 5 --max-runtime-seconds 1800
akb queue watch --exit-when-idle --write-note
akb queue monitor-status
```

Keep the terminal open. While nothing can run, the monitor waits between `watch.poll_seconds` and `watch.idle_poll_seconds` and starts no model. It rereads the settings before each job. A changed workspace or vault path needs a restart.

Press Ctrl+C once to finish the current job and stop. Press it again to cancel that job. The monitor leaves the shared Ollama server running.

`--json` prints one object per line. It has the state, the job and stage where they apply, reason codes, resource measurements and counters. Identical idle states are printed once. `--max-jobs` counts attempts, including failed ones. `--exit-when-idle` also ends the session while jobs are only waiting.

### Resources and processing window

With thresholds in [`[watch]`](configuration.md#continuous-queue-settings), the monitor starts a job only if enough memory, disk space and, for GPU work, video memory is free. It checks again before each expensive stage, for what that stage needs. Text does not need video memory. Publishing finished knowledge needs no model resources.

These checks decide when work starts. They do not limit what a running model uses. A missing measurement counts as insufficient. The check before a job is cautious: an image or video job waits for video memory even if its recognized text is already stored.

`watch.window = "22:00-06:00"` limits when jobs start. A job that is already running can finish later.

## How jobs are chosen

The highest priority comes first, then the earliest eligible time, then the oldest job. A job that cannot run now is passed over without using an attempt.

The queue is read in pages of `4 * inbox.max_schedule_inspect` jobs. If no job in a page can run, the search continues with the next page until it finds one or reaches the end. A long row of blocked jobs therefore delays later work only by the time it takes to check them. After each job the search starts at the top again, so new urgent work waits for at most the current job and one search. Constantly arriving high-priority work can still keep low-priority work waiting.

`akb queue plan` explains a limited number of jobs and changes nothing. If it says that it checked only part of the queue, jobs further back may be able to run.

| Decision | Reason |
| --- | --- |
| `ready`, `ready_local` | Can run now |
| `deferred_eligible_at` | Waits for its next attempt |
| `deferred_cooldown` | The provider reported a limit or did not answer |
| `deferred_resources`, `deferred_schedule` | Memory, disk or the processing window |
| `blocked_authorization`, `blocked_experimental_supervision` | Needs an external provider that this run may not use |
| `blocked_authentication`, `blocked_billing`, `blocked_provider_unavailable` | You need to act at the provider |
| `blocked_reconciliation` | An earlier outcome is uncertain |

### Retries and cooldowns

If a model gives no usable answer, the finished steps are kept and the job is tried again after `inbox.retry_backoff_seconds`. The delay doubles up to `inbox.max_retry_backoff_seconds`. After `inbox.default_max_attempts` attempts the job fails and names the step.

If Ollama does not answer at all, no attempt is used up. Local jobs wait for a short cooldown and continue when it is back. `akb providers runtime` shows cooldowns. A time that the provider did not state is shown as unknown.

## What is reused

Each finished step is stored with a fingerprint (SHA-256) of the input and settings that shaped it. The fingerprint detects changes. It does not prove who wrote a file. Another attempt, or `--reprocess`, repeats only the steps whose input changed.

| Change | Runs again | Reused |
| --- | --- | --- |
| Nothing, or an interruption | Unfinished steps | Finished steps |
| Model, temperature, context, output limit | Relevance, visual description, synthesis | Media, speech, recognized text |
| Topics in `intelligence.scope` | Relevance, and steps that depend on it | Media, speech, recognized text |
| OCR settings or frames | Recognized text, and synthesis if the text changed | Media, speech |
| Whisper model or language | Speech, and synthesis if the text changed | Media, recognized text |
| Ollama address, timeout, retries, keep-alive | Nothing | Everything |
| `media.frame_rate` | Nothing. It applies to new downloads | Everything |
| Only the search index or notes are missing | Index and notes | Everything else, without a model |

`--fresh` with `akb queue run` repeats the model requests. A stored intermediate file that is damaged counts as missing and is built again. Finished knowledge is different: AKB never replaces a damaged `knowledge.json` on its own. [Repair damaged knowledge](recovery.md#a-knowledge-file-is-damaged) Speech and OCR models count by path, name or recorded checksum. If you replace OCR weights in the same folder, delete `ocr.json` in `<workspace>/extractions/<source-id>/` before reprocessing.

Knowledge is published in this order: evidence, then the knowledge file, then the search index, then notes. If a step after the knowledge file fails, only the rest is repeated. Text that you wrote in a note is kept.

## External providers

Queueing a job does not authorize external inference. To allow an external provider for one manual run:

```text
akb queue run --job <job-id> --authorize-external claude-cli --max-requests 2
```

The invocation permission ends with the run. Images also need `--allow-images` and the matching provider settings. The owner can configure unattended external processing separately, with daily request and hourly failure limits. Experimental CLI providers require a supervised run. AKB checks current consent at dispatch. [Intelligence providers](providers.md) · [Background provider settings](service-and-tray.md)

AKB records each external request before sending it. If the process ends before the answer is stored, the request may have been carried out and billed. The job is then held until you decide. [Reconcile uncertain work](recovery.md#an-earlier-outcome-is-uncertain)

## Agent access

An agent with the matching permissions can submit material, inspect the queue, change waiting jobs and start a scoped job through MCP.

1. Grant what you want to delegate: `akb permissions grant inbox.submit --yes`.
2. Ask the agent to add something to AKB. It receives a submission ID and a job ID.
3. To let the agent start a specific job, grant `processing.execute` and `intelligence.local` and ask it to call `akb_start_processing` with that job ID. To allow one download for a resolved video, also grant `queue.download` and `external.fetch` and ask for `akb_start_media_acquisition`. The local MCP host uses the same worker and resource checks as the monitor.
4. Ask the agent for the job's state, or search the finished knowledge.

Submissions from an agent carry the `agent` channel, which the CLI never records. Files from the [capture folder](capture.md) carry `capture`. `akb inbox get` shows it as `runtime_channel`.

For owner-operated processing, use `akb queue watch` or `akb queue run --job <job-id>`. The regular monitor skips jobs reserved for scoped requests. Naming a waiting job explicitly lets the owner take it over. After uncertainty, use reconciliation first. [Scoped tool behavior](mcp.md#inbox-and-queue-tools)

These steps stay with you:

| Situation | What you can run |
| --- | --- |
| The job needs an external provider | `akb queue run --job <job-id> --authorize-external <provider> --max-requests <n>` |
| A video has not been downloaded, and its job still waits | `akb queue run --job <job-id>` |
| A video has not been downloaded, and its job completed | `akb inbox add --source-id <source-id> --reprocess`, then `akb queue run` |
| An earlier outcome is uncertain | `akb queue reconcile <job-id> --dry-run`, then `--confirm-stopped` |
| Many uncertain imports should be examined | `akb queue add --collection "<name>" --limit <n>` |
| A cooldown should end early | `akb providers clear-cooldown <provider>` |

[Agent permissions](permissions.md#inbox-and-processing-permissions) | [MCP tools](mcp.md#inbox-and-queue-tools)

## Limitations

- One job runs at a time. Model requests are not sent in parallel.
- For a video with a caption, AKB normally checks relevance before acquiring media. When a supported video link has no caption, authorized processing can acquire the video to obtain evidence for that check. Without download permission, the source may need review. [Captured video processing](capture.md#videos-from-instagram-and-tiktok)
- A long text is analyzed in several requests, up to `intelligence.evidence_chars` in total. If that is not enough, the result is marked `text_evidence_budget_limited`. The whole text stays stored. Raise the limit or split the file, then reprocess the source.
- A single line longer than one request, such as minified code, is divided inside the line and marked `long_line_divided`. A statement that crosses the division can be missing from the result. Fenced code, labeled prompts and links come from the whole text and are not affected.
- Earlier versions read only the beginning of a text that did not fit into one request. Use `akb inbox add --source-id <source-id> --reprocess` for sources marked `text_evidence_budget_limited`.
- Relevance is decided from the first 3,600 characters of a caption. The knowledge itself uses the whole caption.
- A short link that was processed before it was resolved keeps its own knowledge and cannot be combined automatically.
- The hold for an uncertain outcome applies to one source. AKB cannot tell offline that another link leads to the same content.
- A worker that was killed keeps its job until the lease ends (`inbox.lease_seconds`, 5 minutes by default).
- AKB cannot prove that an external request was carried out exactly once. It tells you when it does not know.
- Processes that leave their process group can survive a cancellation. A model request that is already running may finish first.
- Memory and GPU measurements are unavailable on macOS.

## Storage and durability

The database uses SQLite's `DELETE` journal with `FULL` synchronization. Every submission is stored completely or not at all. Keep the workspace on a local disk. SQLite locking is unreliable on many network and synced folders. Stop the monitor before you copy the workspace as a backup. [Backup and migration](migration.md)

Read-only commands and `--dry-run` never create or upgrade the database. The first command that writes upgrades an older one and keeps its content.

## Settings

| Key in `[inbox]` | Default | Range |
| --- | ---: | --- |
| `default_priority` | 50 | 0–100 |
| `default_run_limit` | 3 | 1–20 |
| `default_list_limit` | 50 | 1–500 |
| `default_max_attempts` | 3 | 1–10 |
| `max_submission_bytes` | 10485760 | 1024–52428800 |
| `max_schedule_inspect` | 50 | 1–200 |
| `lease_seconds` | 300 | 10–3600 |
| `lease_renew_seconds` | 60 | 5–600, at most half of the lease |
| `retry_backoff_seconds` | 60 | 5–3600 |
| `max_retry_backoff_seconds` | 1800 | 10–86400 |
| `unknown_reset_defer_seconds` | 900 | 60–86400 |

The monitor has its own settings in [`[watch]`](configuration.md#continuous-queue-settings). It also collects files from the [capture folder](capture.md), if you set one.

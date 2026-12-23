# Recover queued work

Start with these three commands. They change nothing.

```text
akb queue status
akb queue plan --job <job-id>
akb queue attempts <job-id>
```

`plan` says why a job waits. `attempts` lists every earlier try with its error. `akb queue checkpoints <job-id>` shows which steps finished and can be used again. [How the queue works](inbox.md)

| You see | Go to |
| --- | --- |
| `deferred_cooldown` | [A provider cools down](#a-provider-cools-down) |
| `deferred_resources`, `deferred_schedule` | [Resources or the processing window](#resources-or-the-processing-window) |
| `failed` | [A job failed](#a-job-failed) |
| `staged_missing`, `changed_file_content` | [A submitted file is missing or changed](#a-submitted-file-is-missing-or-changed) |
| `execution_failed` after a disk problem | [A knowledge file is damaged](#a-knowledge-file-is-damaged) |
| `finalization_failed` | [Knowledge exists, but the index or note failed](#knowledge-exists-but-the-index-or-note-failed) |
| `running`, but nothing works on it | [The worker or monitor was interrupted](#the-worker-or-monitor-was-interrupted) |
| `blocked_reconciliation`, `reconciliation_required` | [An earlier outcome is uncertain](#an-earlier-outcome-is-uncertain) |
| `duplicate_active_job`, `reconciliation_conflict` | [A short link cannot be resolved](#a-short-link-cannot-be-resolved) |

## A provider cools down

The provider reported a limit, or did not answer. Other work continues.

```text
akb providers runtime
akb providers clear-cooldown ollama
```

Waiting is usually enough. Clear a cooldown only after you fixed the cause, for example after starting Ollama. Clearing it does not restore a quota and permits nothing. If `owner_action_required` is set, sign in again or check billing at the provider first. Clearing then ends that hold too. A job with an uncertain outcome still needs `akb queue reconcile`. If the retry time is unknown, AKB shows a cautious estimate.

## The daily request allowance is used

`daily_request_limit_reached` means that today's external AI requests reached `providers.unattended_max_requests_per_day`. The limit covers background and manual work. Queued jobs wait for the next day (00:00 UTC). A stopped `akb extract` continues when you run it again, and a stopped reassessment continues with `akb reassess resume <run-id>`. Finished steps are not repeated.

## Resources or the processing window

The monitor found too little free memory, disk space or video memory, or the window in `watch.window` is closed. The job starts when this changes. To run it now without these checks:

```text
akb queue run --job <job-id> --no-download
```

If a measurement remains unavailable and you want the monitor to run without that check, set the corresponding threshold in `[watch]` to 0. [Monitor settings](configuration.md#continuous-queue-settings)

## A job failed

Read the last error, fix its cause, and retry. Finished steps are used again.

```text
akb queue attempts <job-id>
akb queue retry <job-id>
akb queue run --job <job-id>
```

| Error | Cause |
| --- | --- |
| `synthesis_retry_required`, `routing_backend_failed` | The model gave no usable answer in any attempt |
| `ocr_backend_unavailable`, `speech_backend_unavailable` | Check the tool with `akb doctor` |
| `storage_full` | Free some disk space. Earlier knowledge is unchanged |
| `access_unavailable` | The post is private, removed or restricted |
| `download_auth_required` | The site shows the post only after sign-in |
| `rate_limited` | The site asked AKB to slow down. The job waits and tries again |
| `download_failed` | The download failed for another reason. The error names it when yt-dlp did |
| `media_probe_failed`, `frame_extraction_failed`, `audio_extraction_failed` | FFmpeg could not read the video. The error names the reason when FFmpeg did |

Media errors end with what the tool reported, such as `HTTP 404` or `the video file is incomplete`, and its exit code. `no recognized reason` means that the tool gave none that AKB knows. AKB does not store the tool's own output, because it can contain names, addresses or tokens.

A failed download or video does not affect the AI answers that AKB already saved for the source. They stay recorded as received, and a retry uses them again without another request. Only a request without a known outcome needs `akb queue reconcile`.

Each retry allows one more attempt. An agent cannot retry a job that used all its attempts and gets `attempt_limit_reached`.

## A submitted file is missing or changed

AKB processes its own copy of the file and stops if that copy is gone or altered. Add the original again:

```text
akb inbox add --file notes.md
akb queue run --job <returned-job-id> --no-download
```

## A knowledge file is damaged

Damaged intermediate files are built again without your help. AKB does not overwrite a damaged `knowledge.json`, because it may be the only copy. Move it aside, then rebuild it from the stored steps:

1. Open `<workspace>/extractions/<source-id>/` and rename `knowledge.json` to `knowledge.damaged`.
2. Run `akb inbox add --source-id <source-id> --reprocess`.
3. Run `akb queue run --job <returned-job-id> --no-download` using the ID from the submission.

The folder `history` has earlier versions of the record, if there were any.

## Knowledge exists, but the index or note failed

The knowledge is safe. Fix the cause, for example a locked note or a full disk. A retry does only the remaining steps and uses no model:

```text
akb queue retry <job-id>
akb queue run --job <job-id> --write-note
```

`akb sync --write-note` repairs the index and notes of all sources.

## The worker or monitor was interrupted

If you stop the monitor with Ctrl+C, the current job is finished or canceled, and you can start again at once.

After a crash, a killed process or a restart of the computer, the job stays `running` until its lease ends. That takes up to `inbox.lease_seconds`. `akb queue status` then counts it under `expired_leases`, and the next run marks it `blocked`. AKB does not repeat it alone, because it cannot see whether the earlier work is still going on. Check that no `akb` process is left, then find the job and release it:

```text
akb queue list --state running
akb queue reconcile <job-id> --dry-run
akb queue reconcile <job-id> --confirm-stopped
akb queue run --job <job-id>
```

For local work this is safe. Finished steps are used again and the interrupted step is repeated. If the dry run lists uncertain external requests, read the next section first.

## An earlier outcome is uncertain

AKB sent a request to an external provider, or started a download, and did not learn how it ended. It may have been carried out, and it may have been billed.

```text
akb queue reconcile <job-id> --dry-run
```

This lists the provider, the operation and the time. Check the provider's own usage page if cost matters. Then choose:

| Command | Effect |
| --- | --- |
| `akb queue reconcile <job-id> --confirm-stopped --resolution requeue` | The job can run again. **The same request may be sent, and billed, a second time** |
| `akb queue reconcile <job-id> --confirm-stopped --resolution fail` | The job ends as failed. You can retry it later |
| `akb queue reconcile <job-id> --confirm-stopped --resolution cancel` | The job ends as canceled |

`requeue` is the default. It restores no permission, so external work needs `--authorize-external` again. The uncertain request stays in the history.

Until you decide, nothing else processes this source: not the queue, not an agent, and not `akb extract`, `akb process`, `akb reassess` or `akb sources acquire`. Batches leave it out and say so. Pausing, canceling or adding the source again does not lift the hold. You can still search, read its evidence, correct its relevance and run `akb sync`. Other sources are not affected.

## A short link cannot be resolved

`akb sources resolve <source-id>` moves the work of a short link to the real source. It changes nothing if that would mix two histories:

| Error | What to do |
| --- | --- |
| `duplicate_active_job` | Both sources have an active job. Run `akb queue cancel <job-id>` for one of the two named jobs, then resolve again |
| `reconciliation_required` | Settle the named job with `akb queue reconcile`, then resolve again |
| `reconciliation_conflict` about decisions | Choose one with `akb relevance relevant` or `akb relevance irrelevant` for both sources, then resolve again |
| `reconciliation_conflict` about existing knowledge | The short link was already processed. Keep both sources, or use the canonical one for new work |

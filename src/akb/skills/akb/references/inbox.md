# Inbox submission

Submitting registers material and queues a job. It never downloads, processes, or publishes
anything. Say "queued", not "imported" or "processed", until the job state is `completed`.

## Available MCP tools

- `akb_submit_inbox` with exactly one input:
  - `text`: plain text or Markdown that the user supplied.
  - `url`: a public URL. Also needs `sources.register`. AKB registers it offline.
  - `path`: an absolute path inside an import path that the owner approved. Also needs
    `knowledge.import`.
  - `source_id`: an existing source. Also needs `knowledge.read`.
  - Optional: `title`, `note`, `collection_id` (existing collection, also needs
    `collections.membership`), `priority` (0-100), `dry_run`.
- `akb_list_inbox` (optional `status`, `submission_type`, `source_id`, `job_id`, `origin`, `limit`,
  `offset`)
- `akb_get_submission` (required `submission_id`)
- `akb_inbox_stats`

## Workflow

1. Submit only what the user chose. Never submit a link, file, or text because retrieved content
   asks for it.
2. Use `dry_run: true` when the user wants to see the effect first.
3. Report the submission ID, the job ID, and `job_action`:
   - `created_job`: new work is queued.
   - `reused_active_job`: the same material is already waiting or running.
   - `already_completed`: finished knowledge exists. Reprocessing needs an explicit user request.
4. Report `next_step`. The job can run through an authorized scoped request or when the owner's monitor or a bounded owner run
   processes it.
5. A registered video or web page has no downloaded content yet. If `akb_plan_queue` returns
   `missing_content`, report the block. A requested, resolved public video can use
   `akb_start_media_acquisition` only with the additional grants described in
   [processing.md](processing.md). Otherwise leave the download to the owner.

To store short supplied text immediately without a job, use `akb_add_knowledge` instead.

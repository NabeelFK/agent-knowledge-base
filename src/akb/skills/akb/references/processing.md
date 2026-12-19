# Queue and processing management

These tools inspect and manage waiting jobs and can start a scoped request. Change one job at a
time, and only when the user asks for that change.

- `akb_start_processing` requires `job_id`, `processing.execute` and `intelligence.local`.
- `akb_start_media_acquisition` also requires `queue.download` and `external.fetch` and scopes
  one download attempt to the job's resolved public video URL. Use it only when the user asks for
  acquisition. Check `agent_execution` with `akb_get_job` for status.

## Inspect

- `akb_plan_queue` (optional `job_id`, `limit`): the best first call for "why is this waiting?".
  Each entry has a `decision`, an `explanation`, and an `owner_option`. If `inspection_complete` is
  false, more jobs wait behind the checked ones. Do not say that nothing can run.
- `akb_list_jobs` (optional `state`, `job_type`, `source_id`, `min_priority`, `max_priority`,
  `limit`, `offset`), `akb_get_job` (required `job_id`), `akb_queue_stats`
- `akb_get_job_attempts`, `akb_get_job_checkpoints` (required `job_id`): earlier outcomes, and
  whether finished stages can be reused.
- `akb_get_monitor_status`: whether the owner's monitor runs now. Start time, session counts, and
  the stop reason are not recorded.
- `akb_get_resource_status` (optional `job_id`): measured memory, disk, and GPU memory against the
  owner's thresholds.
- `akb_get_provider_runtime` (optional `provider`): cached cooldowns. It is not a live check.

## Change

All take `dry_run`.

- `akb_set_job_priority` (required `job_id`, `priority`)
- `akb_pause_job`, `akb_resume_job` (required `job_id`)
- `akb_cancel_job` (required `job_id`): `canceled` means the waiting job stopped.
  `cancellation_requested` means only that the request was recorded. Check the job state later.
- `akb_retry_job` (required `job_id`): for a failed, canceled, or blocked job within its attempt
  limit. It clears no cooldown and grants no authority.
- `akb_queue_reprocessing`, `akb_queue_reassessment` (required `source_id`, optional `priority`):
  new work for an existing source. Both also need `inbox.submit`. Manual relevance stays in force.

## When a change is refused

- `reconciliation_required`: an earlier attempt has an uncertain outcome. Only the owner can settle
  it, after checking that the work stopped. Do not cancel, resubmit, reassess, or retry around it.
- `owner_action_required`: the block still applies. Report the `owner_option` from the plan.
- `attempt_limit_reached`, `retry_not_permitted`, `invalid_state_transition`: report the state.
- `database_busy`, `policy_busy`: wait briefly and try once more.

Offer an `owner_option` command as something the user can run. Never run it yourself to get around
a denied tool.

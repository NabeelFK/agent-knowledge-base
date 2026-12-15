# Relevance reassessment

Reassessment re-evaluates previously imported sources against updated knowledge interests using
cached text evidence and the configured local loopback Ollama model.

## Available MCP tools

- `akb_plan_reassessment` (optional `source_id`, `relevance`, `status`, `platform`, `collection`,
  `stale_scope`, `limit`) — offline only, no model inference.
- `akb_execute_reassessment` (required `limit`; optional `source_id`, `relevance`, `status`,
  `platform`, `collection`, `stale_scope`) — requires `reassessment.execute`, `intelligence.local`,
  and `evidence.read`.
- `akb_resume_reassessment` (required `run_id`) — resumes pending items in an existing bounded run.
- `akb_get_reassessment_status` (required `run_id`) — inspects outcomes and provenance.
- `akb_list_reassessment_history` (optional `limit`, `offset`) — lists prior runs.

## Recommended workflow

1. Distinguish changing interests (`akb_update_config`), planning (`akb_plan_reassessment`),
   executing (`akb_execute_reassessment`), resuming (`akb_resume_reassessment`), and full media
   extraction (direct-CLI-only).
2. Plan first with `akb_plan_reassessment` and report the selected count and scope.
3. A request to inspect or plan reassessment is **not** authorization to execute inference. Execute
   only when the user explicitly requests execution and the active policy permits it.
4. Report exact totals (`examined`, `newly_relevant`, `newly_irrelevant`, `newly_eligible`,
   `failed`, `remaining_pending`). Never present failed classifications as successful decisions.
5. Manual relevance overrides are preserved unless explicitly cleared by the user.
6. Reassessment never downloads media, runs OCR, transcribes audio, performs full knowledge
   extraction, or falls back to external intelligence providers.
7. If a run is interrupted, resume it with `akb_resume_reassessment` only when appropriate and
   authorized.

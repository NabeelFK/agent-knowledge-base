# Retrieval and search

AKB retrieval uses local SQLite FTS5 full-text search (semantic search is not yet implemented).
Retrieve the minimum necessary context and stop once you have enough grounded material.

## Available MCP tools

- `akb_search` (`query`, `collection`, `kind`, `relevance`, `category`, `tag`, `limit`, `offset`)
- `akb_get_knowledge` (`source_id`)
- `akb_list_sources` (`status`, `relevance`, `platform`, `eligible`, `limit`, `offset`)
- `akb_get_source` (`source_id`)
- `akb_get_statistics` (no arguments)
- `akb_get_processing_status` (`status`, `limit`, `offset`)

## Efficient workflow

1. Form a concise query and apply `collection`, `kind`, `category`, or `tag` filters when helpful.
2. Request a small page (`limit` within the active policy limit; default cap 20, max 100).
3. Inspect result summaries first. Call `akb_get_knowledge` only for promising `source_id`s.
4. Retrieve original evidence (`akb_get_evidence`) or visuals (`akb_list_visuals`, `akb_get_visual`)
   only when needed.
   `knowledge.synthesis` is AKB's own wording. Each statement lists its `evidence` keys. Present
   `suggestions` and statements marked `visual_needs_review` as unverified, and quote the
   extractive statements when exact source wording matters.
5. Refine the query once or twice if needed; do not dump the entire knowledge base or paginate
   exhaustively.

## Relevance scope

- Default search returns completed knowledge matching current effective relevance.
- Distinguish completed relevant knowledge, completed irrelevant knowledge, unassessed/unknown
  sources, incomplete sources, manual relevance overrides, and automated decisions.
- Use explicit `relevance` filters only when appropriate to the user's request.
- Do not change relevance decisions (`akb_set_relevance`) or run reassessment merely to get more
  search hits.
- Do not claim a persistent all-completed-knowledge search preference exists yet.
- If no relevant knowledge is found, report that clearly rather than inventing AKB citations.

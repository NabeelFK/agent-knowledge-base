# Retrieval and search

AKB retrieval uses local SQLite FTS5 full-text search. The owner can add search by meaning with a
local embedding model.
Retrieve the minimum necessary context and stop once you have enough grounded material.

## Available MCP tools

- `akb_search` (`query`, `collection`, `kind`, `relevance`, `category`, `tag`, `visuals`,
  `mode`, `scope`, `limit`, `offset`)
- `akb_find_related` (`id`, `kind`, `collection`, `limit`, `offset`)
- `akb_get_knowledge` (`source_id`)
- `akb_list_sources` (`status`, `relevance`, `platform`, `eligible`, `limit`, `offset`)
- `akb_get_source` (`source_id`)
- `akb_get_statistics` (no arguments)
- `akb_index_status` (no arguments) inspects derived index state.
- `akb_refresh_source_index` requires `source_id` and an `index.manage` grant.
- `akb_review_visual` requires `visual_id` and `review` (`automatic`, `verified`, `rejected`).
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

## Completed knowledge and unprocessed sources

Each result has a `knowledge_state`, and `knowledge_notice` explains every state but the first.

- `completed`: AKB finished the record and grounded it in evidence. Use this as knowledge.
- `provisional`: processing did not finish. Name it as unfinished if you mention it.
- `caption_only`: AKB stores the imported caption and has not examined the media. Its claims are
  the creator's words. Never present them as verified or completed knowledge.
- `metadata_only`: AKB has a link without content.
- `irrelevant`: left out of normal search.

Normal search returns finished records. `akb_list_sources` and explicit `status` or `relevance`
filters also return unprocessed sources. Do not process them unless the user asks.

## Search modes and related knowledge

- Omit `mode`. AKB then uses the owner's default and falls back to words if the model is missing.
  `data.mode` says what was compared and `notes` says why. `hybrid` and `semantic` require
  `intelligence.local`. Without it, search with different wording instead.
- `match.found_by` of only `meaning` is a model's guess. Read the excerpt before relying on it.
- `match.evidence` names the original material. Pass its `evidence_id` as `reference` to
  `akb_get_evidence`. An empty list means that the excerpt has no recorded evidence.
- `visuals: true` returns sources with retained frames and up to three matching `frames` each. Pass
  a `visual_id` to `akb_get_visual`. Frame descriptions are unverified.
- `akb_find_related` starts from an ID you already have. Each result lists `reasons`.

## Relevance scope

- By default, `effective` follows the current relevance decision. The owner can set
  `search.scope` to `completed` to include completed records marked irrelevant or sent to review.
  For an individual search, use the `scope` argument when the user requests a different scope.
  Collection and explicit relevance filters still apply. Incomplete records are excluded from
  `completed` scope.
- Distinguish completed relevant knowledge, completed irrelevant knowledge, unassessed/unknown
  sources, incomplete sources, manual relevance overrides, and automated decisions.
- Use explicit `relevance` filters only when appropriate to the user's request.
- Do not change relevance decisions (`akb_set_relevance`) or run reassessment merely to get more
  search hits.
- If no relevant knowledge is found, report that clearly rather than inventing AKB citations.

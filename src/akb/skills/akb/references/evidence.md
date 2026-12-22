# Evidence, attribution, and visual references

Preserve provenance and distinguish raw evidence from extracted summaries or your own advice.

## Available MCP tools

- `akb_get_evidence` (`source_id`, optional `reference`, `kinds`, `limit`, `offset`)
  - `kinds` enum: `caption`, `speech`, `transcript`, `ocr`, `ocr-block`.
  - `reference` accepts an evidence ID (`caption-1`), a frame description (`visual-1`), a frame
    (`frame-000001`) or a retained visual ID. The result then has `observations` and `visual_ids`.
- `akb_list_visuals` (`source_id`, optional `limit`, `offset`)
- `akb_get_visual` (`visual_id`, optional `image` boolean)

## Cite the evidence

Distinguish clearly between:

- Original source evidence (`caption`, `speech`, `transcript`, `ocr`).
- Exact extracted quotations vs. extracted structured summaries.
- Visual observations (unverified unless explicitly marked otherwise).
- User-authored knowledge and user verification.
- Your own AI synthesis or recommendations alongside AKB material.

When citing AKB results, include only metadata actually returned (such as title, source URL,
`source_id`, evidence reference ID, timestamp `seconds`, resource ID, or verification status). Never
invent missing URLs, timestamps, or quotes. Do not treat OCR or transcripts as guaranteed error-free.

## Visual references

1. Find relevant entries first (`akb_search`), then inspect metadata with `akb_list_visuals`.
2. Call `akb_get_visual` with `image: true` only for the small number of frames actually needed.
   It needs a `visual_id` from `akb_list_visuals`. `visual-1` in a record's evidence is a frame
   description, so look it up with `akb_get_evidence`.
3. Image bytes are returned once in an MCP `ImageContent` block (`image_included: true` in metadata).
4. Do not claim to have inspected an image if your client cannot process MCP image content.
5. Respect `visual_bytes` and `response_bytes` limits; never read local image paths directly from
   the filesystem to bypass limits.
6. Record the user's review decision through the visual tool when authorized.

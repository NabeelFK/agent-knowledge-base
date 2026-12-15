# Evidence, attribution, and visual references

Preserve provenance and distinguish raw evidence from extracted summaries or your own advice.

## Available MCP tools

- `akb_get_evidence` (`source_id`, optional `reference`, `kinds`, `limit`, `offset`)
  - `kinds` enum: `caption`, `transcript`, `ocr`, `visual_observation`, `imported_text`, `url`.
- `akb_list_visuals` (`source_id`, optional `limit`, `offset`)
- `akb_get_visual` (`visual_id`, optional `image` boolean)

## Evidence-backed answers

Distinguish clearly between:

- Original source evidence (`caption`, `transcript`, `ocr`, `imported_text`, `url`).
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
3. Image bytes are returned once in an MCP `ImageContent` block (`image_included: true` in metadata).
4. Do not claim to have inspected an image if your client cannot process MCP image content.
5. Respect `visual_bytes` and `response_bytes` limits; never read local image paths directly from
   the filesystem to bypass limits.
6. Visual review decisions (`visuals.review`) remain a direct local CLI operation.

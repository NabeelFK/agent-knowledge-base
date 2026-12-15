# Collections

Collections are user-managed groupings of existing sources and registered resources.

## Available MCP tools

- `akb_list_collections` (`limit`, `offset`)
- `akb_get_collection` (required `collection` ID or name; optional `limit`, `offset`)
- `akb_get_item_collections` (required `kind` in `source`|`resource`, `item_id`; optional `limit`, `offset`)
- `akb_create_collection` (required `name`; optional `description`)
- `akb_update_collection` (required `collection`; optional `name`, `description`)
- `akb_update_collection_membership` (required `collection`; optional `add` boolean default `true`,
  `sources` list, `resources` list)

## Guidelines

- Keep collections distinct from knowledge entries, sources, resources, relevance classifications,
  and knowledge interests (`intelligence.scope`).
- Check existing collections (`akb_list_collections`) before creating a new one to avoid duplicates.
- Do not automatically reorganize collections without an explicit user request.
- Removing a membership link (`add: false`) removes only the association; it never deletes the
  underlying source, resource, or knowledge record.
- Collection deletion (`collections.delete`) is withheld from MCP because trusted human approval is
  not yet verified across clients. If asked to delete a collection, explain that deletion requires
  the owner's direct local CLI (`akb collections delete <id> --yes`) and do not run shell commands
  to bypass MCP.

"""Capability catalog for the agent boundary and the audited direct CLI surface."""

from dataclasses import dataclass
from types import MappingProxyType

from akb.permissions import PERMISSIONS
from akb.queue_contracts import CONTRACTS


@dataclass(frozen=True)
class Operation:
    description: str
    permissions: tuple[str, ...]
    effects: tuple[str, ...]
    arguments: tuple[str, ...] = ()
    agent: bool = True
    approval: bool = False
    preview: bool = False
    limit: str | None = None
    conditional_permissions: tuple[tuple[str, str], ...] = ()

    def public(self, name: str) -> dict:
        return {
            "operation": name,
            "description": self.description,
            "permissions": list(self.permissions),
            "effects": list(self.effects),
            "arguments": list(self.arguments),
            "agent": self.agent,
            "approval": self.approval,
            "preview": self.preview,
            "limit": self.limit,
            "conditional_permissions": dict(self.conditional_permissions),
        }


def op(description, permissions, effects, arguments="", **options):
    return Operation(
        description,
        tuple(permissions.split()),
        tuple(effects.split()),
        tuple(arguments.split()),
        **options,
    )


OPERATIONS = MappingProxyType(
    {
        **{
            name: op(
                spec.description,
                spec.permission,
                (
                    "db.read db.write workspace.write subprocess local_inference external_network"
                    if name == "queue.acquire"
                    else "db.read db.write workspace.write subprocess local_inference"
                    if name == "queue.start"
                    else "db.read db.write workspace.write"
                    if name == "inbox.submit"
                    else "db.read db.write"
                    if spec.write
                    else "workspace.read local_diagnostics"
                    if name == "resources.status"
                    else "db.read workspace.read"
                ),
                " ".join(spec.fields),
                conditional_permissions=spec.conditional,
                limit=spec.limit,
            )
            for name, spec in CONTRACTS.items()
        },
        "queue.execute": op(
            "Execute a bounded owner queue run with the configured routing.",
            "processing.execute intelligence.local",
            "db.write workspace.write subprocess",
            agent=False,
        ),
        "queue.reconcile": op(
            "Settle a job with an uncertain outcome after confirming that its work stopped.",
            "processing.execute",
            "db.write eligibility.write",
            agent=False,
        ),
        "monitor.manage": op(
            "Start or stop an owner-controlled monitor.",
            "processing.execute",
            "db.write subprocess",
            agent=False,
        ),
        "providers.clear_cooldown": op(
            "Clear a cached provider cooldown.",
            "processing.execute",
            "db.write",
            agent=False,
        ),
        "knowledge.search": op(
            "Search indexed knowledge and resource excerpts by words, and by meaning if the owner "
            "turned it on and granted intelligence.local.",
            "knowledge.read resources.read",
            "db.read workspace.read knowledge.read resources.read local_inference",
            "query collection kind relevance category tag visuals mode scope limit offset",
            limit="results",
            conditional_permissions=(("visuals", "visuals.read"),),
        ),
        "knowledge.related": op(
            "Find entries related to a source or resource, with reasons and without a model.",
            "knowledge.read resources.read",
            "db.read workspace.read knowledge.read resources.read",
            "id kind collection limit offset",
            limit="results",
        ),
        "knowledge.get": op(
            "Read one source with recorded quotes, resources and visual metadata.",
            "knowledge.read evidence.read resources.read visuals.read relevance.read",
            "db.read workspace.read knowledge.read evidence.read resources.read visuals.read",
            "source_id",
        ),
        "sources.list": op(
            "Discover imports and extraction eligibility.",
            "knowledge.read relevance.read processing.inspect",
            "db.read workspace.read knowledge.read",
            "status relevance platform eligible limit offset",
            limit="results",
        ),
        "sources.get": op(
            "Inspect an imported source, evidence metadata and effective relevance.",
            "knowledge.read relevance.read evidence.read resources.read visuals.read processing.inspect",
            "db.read workspace.read knowledge.read evidence.read resources.read visuals.read",
            "source_id",
        ),
        "sources.register": op(
            "Register one public source URL offline through the source adapter registry without downloading.",
            "sources.register",
            "db.write",
            "url dry_run",
            preview=True,
        ),
        "evidence.get": op(
            "Read paginated evidence associated with one source.",
            "knowledge.read evidence.read resources.read visuals.read",
            "db.read workspace.read evidence.read resources.read visuals.read",
            "source_id reference kinds limit offset",
            limit="results",
        ),
        "visuals.list": op(
            "List registered retained frames.",
            "visuals.read",
            "db.read workspace.read visuals.read",
            "source_id limit offset",
            limit="results",
        ),
        "visuals.get": op(
            "Read a registered frame with optional bounded image data.",
            "visuals.read",
            "db.read workspace.read visuals.read",
            "visual_id image",
            limit="visual_bytes",
        ),
        "statistics.get": op(
            "Read workspace and processing statistics.",
            "knowledge.read resources.read collections.read visuals.read processing.inspect",
            "db.read workspace.read knowledge.read resources.read visuals.read",
        ),
        "resources.list": op(
            "List registered resources.",
            "resources.read",
            "db.read workspace.read resources.read",
            "missing kind limit offset",
            limit="results",
        ),
        "resources.get": op(
            "Read registered resource metadata and source references, and on request the stored "
            "text of a resource that AKB holds.",
            "resources.read knowledge.read evidence.read",
            "db.read workspace.read resources.read knowledge.read evidence.read",
            "resource_id content content_offset",
        ),
        "resources.register": op(
            "Store a resource URL and its manual source without fetching it.",
            "resources.write knowledge.write",
            "db.write workspace.write resources.write knowledge.write index.write",
            "url kind title",
        ),
        "resources.update": op(
            "Correct resource metadata or verification.",
            "resources.write",
            "db.write workspace.read resources.write index.write",
            "resource_id name kind verification",
            conditional_permissions=(("verification", "resources.verify"),),
        ),
        "knowledge.add": op(
            "Store supplied text and its detected resources, then update the index.",
            "knowledge.write resources.write",
            "db.write workspace.write knowledge.write resources.write index.write",
            "text title category kind",
        ),
        "knowledge.import": op(
            "Read an approved file, store it, and update detected resources and the index.",
            "knowledge.write knowledge.import resources.write",
            "db.write approved_file.read workspace.write knowledge.write resources.write index.write",
            "file title category kind",
            limit="import_bytes",
        ),
        "collections.list": op(
            "List collections.", "collections.read", "db.read", "limit offset", limit="results"
        ),
        "collections.get": op(
            "Inspect a collection with members.",
            "collections.read knowledge.read resources.read",
            "db.read knowledge.read resources.read",
            "collection limit offset",
            limit="results",
        ),
        "collections.item": op(
            "List the collections containing a source or resource.",
            "collections.read",
            "db.read",
            "kind item_id limit offset",
            limit="results",
        ),
        "collections.create": op(
            "Create collection metadata.", "collections.write", "db.write", "name description"
        ),
        "collections.update": op(
            "Rename or describe a collection.",
            "collections.write",
            "db.write",
            "collection name description",
        ),
        "collections.membership": op(
            "Add or remove links to existing sources and resources.",
            "collections.membership knowledge.read resources.read",
            "db.write",
            "collection add sources resources",
            limit="members",
        ),
        "collections.delete": op(
            "Delete a collection and its membership associations.",
            "collections.delete destructive.execute",
            "db.write destructive",
            "collection",
            approval=True,
            preview=True,
            limit="members",
        ),
        "relevance.set": op(
            "Set or clear a user's relevance decision and refresh affected facets.",
            "relevance.write",
            "db.write workspace.read relevance.write index.write",
            "source_id decision reason",
        ),
        "config.get": op(
            "Inspect recognized settings with sensitive values removed.",
            "config.read",
            "config.read",
            "key",
        ),
        "config.update": op(
            "Prepare or apply an ordinary configuration update.",
            "config.write",
            "config.read config.write",
            "updates resets",
            preview=True,
        ),
        "reassessment.plan": op(
            "Plan a bounded relevance reassessment offline.",
            "reassessment.plan knowledge.read evidence.read",
            "db.read workspace.read evidence.read",
            "source_id relevance status platform collection stale_scope limit",
            limit="reassessment",
        ),
        "reassessment.execute": op(
            "Run bounded local Ollama classification and persist outcomes.",
            "reassessment.execute intelligence.local evidence.read",
            "db.write workspace.read evidence.read local_inference eligibility.write index.write",
            "source_id relevance status platform collection stale_scope limit",
            limit="reassessment",
        ),
        "reassessment.resume": op(
            "Resume pending local classifications.",
            "reassessment.execute intelligence.local evidence.read",
            "db.write workspace.read evidence.read local_inference eligibility.write index.write",
            "run_id",
            limit="reassessment",
        ),
        "reassessment.status": op(
            "Read reassessment outcomes and provenance.",
            "reassessment.plan knowledge.read evidence.read",
            "db.read evidence.read",
            "run_id",
        ),
        "reassessment.history": op(
            "List reassessment runs.",
            "reassessment.plan",
            "db.read",
            "limit offset",
            limit="results",
        ),
        "processing.status": op(
            "Inspect processing state via source discovery.",
            "processing.inspect knowledge.read relevance.read",
            "db.read workspace.read knowledge.read",
            "status limit offset",
            limit="results",
        ),
        # Implemented CLI operations without an agent adapter. Visibility is never authorization.
        "vault.initialize": op(
            "Create or update the vault scaffold.", "", "vault.write", agent=False
        ),
        "capabilities.doctor": op(
            "Probe local executables and optionally run local backend checks.",
            "",
            "workspace.read subprocess local_inference",
            agent=False,
        ),
        "sources.import_export": op(
            "Import source records from a supplied platform export.",
            "knowledge.import",
            "file.read db.write index.write",
            agent=False,
            preview=True,
        ),
        "sources.resolve": op(
            "Resolve an unresolved short URL via bounded redirect inspection.",
            "sources.acquire external.fetch",
            "db.write external_network",
            agent=False,
            preview=True,
        ),
        "sources.acquire": op(
            "Acquire public metadata for a registered source.",
            "sources.acquire external.fetch",
            "db.write external_network",
            agent=False,
            preview=True,
        ),
        "resources.attach": op(
            "Attach local material or an already-obtained link.",
            "resources.acquire",
            "db.write approved_file.read workspace.write index.write",
            "resource_id file url description",
        ),
        "resources.detach": op(
            "Remove an attachment association and retain the original file.",
            "resources.acquire",
            "db.write index.write optional_vault.write",
            agent=False,
        ),
        "visuals.review": op(
            "Review a retained frame.",
            "visuals.review",
            "db.write",
            "visual_id review",
        ),
        "config.sensitive": op(
            "Change path, endpoint, or other sensitive configuration.",
            "config.write",
            "config.write sensitive",
            agent=False,
            preview=True,
            approval=True,
        ),
        "processing.plan": op(
            "Preview the processing queue.",
            "processing.inspect",
            "db.read workspace.read",
            agent=False,
            preview=True,
        ),
        "processing.execute": op(
            "Process a CLI batch of up to 1,000 sources. Media mode can fetch video and launch tools.",
            "processing.execute external.fetch",
            "db.write workspace.write subprocess external_network",
            agent=False,
        ),
        "processing.extract": op(
            "Extract or reprocess a source, possibly fetching media and publishing notes.",
            "processing.execute intelligence.local external.fetch",
            "db.write workspace.write subprocess local_inference external_network optional_vault.write",
            agent=False,
            preview=True,
        ),
        "processing.retry": op(
            "Reset an existing failed media queue item.",
            "processing.execute",
            "db.write eligibility.write",
            agent=False,
        ),
        "model.verify": op(
            "Check the local model and its integrity.", "", "file.read", agent=False
        ),
        "model.download": op(
            "Download selected model weights.",
            "external.fetch",
            "external_network file.write",
            agent=False,
            approval=True,
        ),
        "index.status": op(
            "Inspect aggregate derived index state.",
            "processing.inspect",
            "db.read",
        ),
        "index.refresh_source": op(
            "Refresh derived entries for one known source and its resource references.",
            "index.manage",
            "db.write workspace.read index.write",
            "source_id",
            limit="results",
        ),
        "index.rebuild": op(
            "Rebuild FTS from stored workspace records.",
            "index.manage",
            "db.write workspace.read index.write",
            agent=False,
        ),
        "index.sync": op(
            "Rebuild derived records, registry and indexes and optionally publish notes.",
            "index.manage",
            "db.write workspace.write index.write optional_vault.write",
            agent=False,
        ),
        "retention.plan": op(
            "Summarize the cleanup impact for one source.",
            "retention.manage",
            "db.read workspace.read",
            "source_id category minimum_days",
        ),
        "retention.cleanup": op(
            "Remove selected staged or retained workspace files.",
            "retention.manage destructive.execute",
            "db.write workspace.read workspace.write destructive",
            agent=False,
            preview=True,
            approval=True,
        ),
        "discord.status": op(
            "Legacy maintenance: report leftover records of retired Discord capture offline.",
            "",
            "db.read credential.read",
            agent=False,
        ),
        "discord.disconnect": op(
            "Legacy maintenance: remove this workspace's retired Discord bot token.",
            "",
            "credential.write",
            agent=False,
        ),
        "telegram.setup": op(
            "Pair a private Telegram bot and store its token.",
            "external.fetch",
            "external_network credential.write db.write",
            agent=False,
        ),
        "telegram.identify": op(
            "Show the numeric IDs of private senders to your bot, storing nothing.",
            "external.fetch",
            "external_network",
            agent=False,
        ),
        "telegram.status": op(
            "Inspect local Telegram receiver state.",
            "",
            "db.read",
            agent=False,
        ),
        "telegram.sync": op(
            "Collect Telegram captures and send inbox acceptance receipts.",
            "external.fetch",
            "external_network credential.read db.write",
            agent=False,
        ),
        "telegram.disconnect": op(
            "Withdraw Telegram consent and remove the stored bot token.",
            "",
            "credential.write db.write",
            agent=False,
        ),
        "telegram.notice": op("Read the Telegram privacy notice.", "", "", agent=False),
        "telegram.consent": op(
            "Accept the current Telegram privacy notice.", "", "db.write", agent=False
        ),
        "telegram.list": op("List held Telegram captures.", "", "db.read", agent=False),
        "telegram.key": op(
            "Create, check, export or import the Telegram encryption key.",
            "",
            "credential.read credential.write db.write",
            agent=False,
        ),
        "telegram.show": op(
            "Decrypt one held Telegram part for the owner.",
            "",
            "credential.read db.read",
            agent=False,
        ),
        "telegram.delete": op(
            "Delete one held Telegram capture.", "", "db.write workspace.write", agent=False
        ),
        "telegram.expire": op(
            "Expire Telegram holds and retry file cleanup.",
            "",
            "db.write workspace.write",
            agent=False,
        ),
        "telegram.purge": op(
            "Disconnect, delete local Telegram captures and erase the encryption key.",
            "",
            "credential.write db.write workspace.write",
            agent=False,
        ),
        "setup.detect": op(
            "Detect local hardware, optional tools, intelligence providers, and agent clients.",
            "",
            "local_diagnostics",
            agent=False,
        ),
        "setup.configure": op(
            "Run interactive or noninteractive owner onboarding and configuration.",
            "",
            "config.write workspace.write optional_vault.write",
            agent=False,
        ),
        "setup.migrate_notes": op(
            "Preview or upgrade legacy pre-marker Obsidian notes while preserving user edits.",
            "",
            "vault.write",
            agent=False,
        ),
        "service.install": op(
            "Register a user-level login startup service bound to this workspace.",
            "",
            "os_service.write",
            agent=False,
        ),
        "service.uninstall": op(
            "Remove user-level login startup registration without touching user data.",
            "",
            "os_service.write",
            agent=False,
        ),
        "service.control": op(
            "Start, stop, restart, pause, or resume the owner monitor service.",
            "",
            "os_service.write workspace.write",
            agent=False,
        ),
        "service.status": op(
            "Inspect user-level login service registration and live monitor state.",
            "",
            "local_diagnostics",
            agent=False,
        ),
        "service.logs": op(
            "Read privacy-safe rotating status logs for the local monitor service.",
            "",
            "workspace.read",
            agent=False,
        ),
        "tray.status": op(
            "Inspect live monitor, Telegram, queue, and startup status headless.",
            "",
            "db.read local_diagnostics",
            agent=False,
        ),
        "tray.run": op(
            "Run the optional lightweight system tray or menu bar status utility.",
            "",
            "ui_tray local_diagnostics",
            agent=False,
        ),
    }
)
assert all(set(operation.permissions) <= PERMISSIONS.keys() for operation in OPERATIONS.values())

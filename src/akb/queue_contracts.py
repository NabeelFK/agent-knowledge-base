"""Agent inbox and processing contracts shared by the gateway and the MCP tools.

Each entry defines the registered operation, its permissions, and its strict argument schema
once. The gateway adapter validates arguments against the same schema that clients discover.
"""

import re
from dataclasses import dataclass, field
from types import MappingProxyType

from akb.errors import RequestError
from akb.inbox import SUBMISSION_STATUSES, SUBMISSION_TYPES
from akb.intelligence.providers import PROVIDER_SPECS
from akb.queue_service import JOB_STATES, JOB_TYPES


def text(maximum, description, **constraints):
    return {"type": "string", "maxLength": maximum, "description": description, **constraints}


def option(values, description):
    return {"type": "string", "enum": sorted(values), "description": description}


def integer(minimum, maximum, description):
    return {"type": "integer", "minimum": minimum, "maximum": maximum, "description": description}


JOB = text(28, "Job ID.", pattern=r"^job-[a-f0-9]{24}$")
SUBMISSION = text(28, "Submission ID.", pattern=r"^sub-[a-f0-9]{24}$")
COLLECTION = text(43, "Existing collection ID.", pattern=r"^collection-[a-f0-9]{32}$")
SOURCE = text(140, "Source ID.")
PRIORITY = integer(0, 100, "Higher runs first.")
DRY_RUN = {"type": "boolean", "description": "Preview without changing anything."}
PAGE = {
    "limit": integer(1, 100, "Maximum items to return."),
    "offset": integer(0, 100_000, "Pagination offset."),
}


@dataclass(frozen=True)
class Contract:
    tool: str
    permission: str
    description: str
    fields: dict = field(default_factory=dict)
    required: tuple[str, ...] = ()
    write: bool = False
    conditional: tuple[tuple[str, str], ...] = ()
    limit: str | None = None
    # True when the change can stop work or discard a queued request.
    interrupts: bool = False

    def schema(self) -> dict:
        return {
            "type": "object",
            "properties": self.fields,
            "required": list(self.required),
            "additionalProperties": False,
        }

    def check(self, arguments: dict) -> None:
        """Apply the published schema. Callers outside MCP receive the same validation."""
        for name in (*self.required, *arguments):
            if name not in self.fields or not _matches(arguments.get(name), self.fields[name]):
                shown = f"'{name}' " if name in self.fields else ""
                raise RequestError(
                    f"Operation argument {shown}is missing or invalid.", "invalid_request"
                )


def _matches(value, schema) -> bool:
    if schema["type"] == "boolean":
        return type(value) is bool
    if schema["type"] == "integer":
        return type(value) is int and schema["minimum"] <= value <= schema["maximum"]
    if type(value) is not str or "\x00" in value:
        return False
    if "enum" in schema:
        return value in schema["enum"]
    # Escaped surrogates are valid JSON but cannot be stored as UTF-8.
    if len(value) > schema["maxLength"] or any("\ud800" <= char <= "\udfff" for char in value):
        return False
    return "pattern" not in schema or re.fullmatch(schema["pattern"], value) is not None


def change(tool, permission, description, *, more=None, required=(), interrupts=False):
    return Contract(
        tool,
        permission,
        description,
        {"job_id": JOB, **(more or {}), "dry_run": DRY_RUN},
        ("job_id", *required),
        write=True,
        interrupts=interrupts,
    )


def queue_source(tool, permission, description):
    return Contract(
        tool,
        f"inbox.submit {permission}",
        description,
        {"source_id": SOURCE, "priority": PRIORITY, "dry_run": DRY_RUN},
        ("source_id",),
        write=True,
    )


CONTRACTS = MappingProxyType(
    {
        "inbox.list": Contract(
            "akb_list_inbox",
            "inbox.read",
            "List inbox submissions with the state of their jobs.",
            {
                "status": option(SUBMISSION_STATUSES, "Filter by status."),
                "submission_type": option(SUBMISSION_TYPES, "Filter by type."),
                "source_id": SOURCE,
                "job_id": JOB,
                "origin": text(64, "Filter by origin label. Agent submissions use 'agent'."),
                **PAGE,
            },
            limit="results",
        ),
        "inbox.get": Contract(
            "akb_get_submission",
            "inbox.read",
            "Inspect one inbox submission and its job.",
            {"submission_id": SUBMISSION},
            ("submission_id",),
        ),
        "inbox.stats": Contract(
            "akb_inbox_stats", "inbox.read", "Count inbox submissions by status and type."
        ),
        "inbox.submit": Contract(
            "akb_submit_inbox",
            "inbox.submit",
            "Register and queue exactly one URL, text, approved local file, or existing source. "
            "Nothing is downloaded or processed by this call.",
            {
                "url": text(4096, "Public URL to register offline."),
                "text": text(65536, "Plain text or Markdown."),
                "path": text(4096, "Absolute path inside an approved import path."),
                "source_id": SOURCE,
                "title": text(200, "Title for the submission."),
                "note": text(500, "Note about the submission."),
                "collection_id": COLLECTION,
                "priority": PRIORITY,
                "dry_run": DRY_RUN,
            },
            write=True,
            conditional=(
                ("url", "sources.register"),
                ("path", "knowledge.import"),
                ("source_id", "knowledge.read"),
                ("collection_id", "collections.membership"),
            ),
            limit="import_bytes",
        ),
        "queue.list": Contract(
            "akb_list_jobs",
            "queue.read",
            "List processing jobs in scheduling order.",
            {
                "state": option(JOB_STATES, "Filter by state."),
                "job_type": option(JOB_TYPES, "Filter by type."),
                "source_id": SOURCE,
                "min_priority": PRIORITY,
                "max_priority": PRIORITY,
                **PAGE,
            },
            limit="results",
        ),
        "queue.get": Contract(
            "akb_get_job",
            "queue.read",
            "Inspect one processing job.",
            {"job_id": JOB},
            ("job_id",),
        ),
        "queue.stats": Contract(
            "akb_queue_stats",
            "queue.read",
            "Count jobs by state, including those that need owner reconciliation.",
        ),
        "queue.plan": Contract(
            "akb_plan_queue",
            "queue.read",
            "Explain which jobs a local owner monitor could run now, why others wait, and what "
            "the owner can do. Runs nothing and contacts no provider.",
            {"job_id": JOB, "limit": integer(1, 20, "Maximum jobs per group.")},
            limit="results",
        ),
        "queue.attempts": Contract(
            "akb_get_job_attempts",
            "queue.read",
            "List a job's attempts, newest first, with outcomes and error codes.",
            {"job_id": JOB, **PAGE},
            ("job_id",),
            limit="results",
        ),
        "queue.checkpoints": Contract(
            "akb_get_job_checkpoints",
            "queue.read",
            "Check a job's stored stages, whether the next attempt can reuse them, and its "
            "external dispatch markers.",
            {"job_id": JOB, **PAGE},
            ("job_id",),
            limit="results",
        ),
        "queue.start": Contract(
            "akb_start_processing",
            "processing.execute intelligence.local",
            "Start one queued job using local processing and cached media.",
            {"job_id": JOB},
            ("job_id",),
            write=True,
        ),
        "queue.acquire": Contract(
            "akb_start_media_acquisition",
            "processing.execute intelligence.local queue.download external.fetch",
            "Start one queued job with permission for one download of its resolved video URL.",
            {"job_id": JOB},
            ("job_id",),
            write=True,
        ),
        "queue.priority": change(
            "akb_set_job_priority",
            "queue.prioritize",
            "Change one job's priority.",
            more={"priority": PRIORITY},
            required=("priority",),
        ),
        "queue.pause": change(
            "akb_pause_job", "queue.pause", "Pause one waiting job.", interrupts=True
        ),
        "queue.resume": change(
            "akb_resume_job",
            "queue.resume",
            "Return one paused job to the queue. A pending backoff stays in force.",
        ),
        "queue.cancel": change(
            "akb_cancel_job",
            "queue.cancel",
            "Cancel one waiting job, or record a cancellation request for a running job. "
            "A recorded request does not mean that the work has stopped.",
            interrupts=True,
        ),
        "queue.retry": change(
            "akb_retry_job",
            "queue.retry",
            "Requeue one failed, canceled, or blocked job within its attempt limit.",
        ),
        "queue.reprocess": queue_source(
            "akb_queue_reprocessing",
            "queue.reprocess",
            "Queue a complete new processing pass for an existing source.",
        ),
        "queue.reassess": queue_source(
            "akb_queue_reassessment",
            "queue.reassess",
            "Queue a relevance reassessment for an existing source. "
            "Manual relevance decisions are kept.",
        ),
        "monitor.status": Contract(
            "akb_get_monitor_status",
            "monitor.read",
            "Report whether the owner's queue monitor is running.",
        ),
        "resources.status": Contract(
            "akb_get_resource_status",
            "resources.inspect",
            "Measure available memory, disk, and configured GPU memory against the owner's "
            "thresholds.",
            {"job_id": JOB},
            conditional=(("job_id", "queue.read"),),
        ),
        "providers.runtime": Contract(
            "akb_get_provider_runtime",
            "providers.runtime.read",
            "Inspect cached provider cooldowns and failures. No provider is contacted.",
            {"provider": option(PROVIDER_SPECS, "Filter by provider.")},
        ),
    }
)

"""Local owner-managed policy. Ordinary configuration never supplies permissions."""

from dataclasses import dataclass, replace
from pathlib import Path
from types import MappingProxyType
from uuid import uuid4

from akb.access_paths import Boundary, lexical
from akb.config_file import Revision, publish, snapshot, writable_target
from akb.errors import AKBError, RequestError
from akb.intelligence.ollama import strict_json
from akb.storage import json_text

POLICY_VERSION = 1
POLICY_LOCK = ".akb-policy.lock"
PERMISSIONS = MappingProxyType(
    {
        "knowledge.read": "Search or inspect knowledge and imported sources.",
        "knowledge.write": "Store directly supplied knowledge.",
        "knowledge.import": "Read approved local files for manual import.",
        "evidence.read": "Read stored source evidence.",
        "visuals.read": "Read registered visual references.",
        "visuals.review": "Change review decisions on retained visuals.",
        "resources.read": "Inspect resource metadata and search excerpts.",
        "resources.write": "Register a resource or correct its metadata.",
        "resources.acquire": "Attach material already obtained by the user.",
        "resources.verify": "Change a resource's verification state.",
        "collections.read": "Inspect collections and memberships.",
        "collections.write": "Create, rename or describe collections.",
        "collections.membership": "Add or remove membership links.",
        "collections.delete": "Request deletion of a collection and its links.",
        "relevance.read": "Inspect effective and manual relevance.",
        "relevance.write": "Record or clear a manual relevance override.",
        "config.read": "Inspect redacted configuration.",
        "config.write": "Change ordinary configuration settings.",
        "reassessment.plan": "Plan reassessment offline and inspect run status.",
        "reassessment.execute": "Record new automated decisions and processing eligibility.",
        "intelligence.local": "Send bounded local evidence to loopback Ollama.",
        "intelligence.external": "Send bounded evidence to an explicitly authorized external intelligence provider.",
        "processing.inspect": "Inspect the state of processing.",
        "processing.execute": "Run media processing or extraction.",
        "inbox.read": "Inspect durable inbox metadata.",
        "inbox.submit": "Register a durable inbox submission without acquisition.",
        "queue.read": "Inspect queue jobs, scheduling and recovery metadata.",
        "queue.prioritize": "Change job priority.",
        "queue.pause": "Pause waiting jobs.",
        "queue.resume": "Resume paused jobs.",
        "queue.cancel": "Cancel waiting jobs or request active cancellation.",
        "queue.retry": "Retry eligible jobs within their existing limits.",
        "queue.reprocess": "Submit an explicit reprocessing job.",
        "queue.reassess": "Submit an explicit queued reassessment job.",
        "queue.download": "Authorize one download for a specific agent processing job.",
        "monitor.read": "Probe whether the owner monitor is active.",
        "resources.inspect": "Measure bounded local resource availability.",
        "providers.runtime.read": "Inspect cached provider scheduling observations.",
        "sources.register": "Register one public source URL offline without downloading.",
        "sources.acquire": "Resolve short URLs or acquire public metadata from external sources.",
        "index.manage": "Synchronize or rebuild derived indexes.",
        "external.fetch": "Retrieve media or weights from an external destination.",
        "retention.manage": "Inspect and apply retention policy.",
        "destructive.execute": "Authorize materially destructive operations with a trusted approval.",
    }
)
READ_ONLY = frozenset(
    {
        "knowledge.read",
        "evidence.read",
        "visuals.read",
        "resources.read",
        "collections.read",
        "relevance.read",
        "processing.inspect",
        "inbox.read",
        "queue.read",
        "monitor.read",
        "providers.runtime.read",
    }
)
PROFILES = MappingProxyType(
    {
        "disabled": frozenset(),
        "read-only": READ_ONLY,
        "knowledge-editor": READ_ONLY
        | {
            "knowledge.write",
            "resources.write",
            "collections.write",
            "collections.membership",
        },
        "knowledge-worker": READ_ONLY
        | {
            "knowledge.write",
            "resources.write",
            "collections.write",
            "collections.membership",
            "inbox.submit",
            "sources.register",
            "relevance.write",
            "processing.execute",
            "intelligence.local",
        },
        "custom": frozenset(),
    }
)
# Built-in profiles gained these read permissions after policies were already in use. A policy
# saved earlier stays valid and keeps exactly its recorded grants until the owner selects the
# profile again, so an upgrade never widens access.
ADDED_TO_PROFILES = frozenset(
    {"inbox.read", "queue.read", "monitor.read", "providers.runtime.read"}
)


def recorded_profile(profile: str, granted: frozenset[str]) -> bool:
    current = PROFILES[profile]
    return profile == "custom" or granted in (current, current - ADDED_TO_PROFILES)


# (default, absolute maximum); the gateway also respects existing service limits.
LIMITS = MappingProxyType(
    {
        "results": (20, 100),
        "members": (50, 200),
        "reassessment": (10, 25),
        "import_bytes": (256 * 1024, 2 * 1024 * 1024),
        "evidence_bytes": (2 * 1024 * 1024, 16 * 1024 * 1024),
        "visual_bytes": (512 * 1024, 2 * 1024 * 1024),
        "response_bytes": (1024 * 1024, 4 * 1024 * 1024),
        "local_timeout": (120, 180),
    }
)
MAX_IMPORT_BOUNDARIES = 32


class AuthorizationError(RequestError):
    """An authorization failure with a stable code and safe explanatory text."""


def invalid_policy() -> AuthorizationError:
    return AuthorizationError(
        "Agent policy is invalid. Use local permissions administration.", "invalid_policy"
    )


@dataclass(frozen=True)
class Policy:
    workspace: Path
    revision: str = ""
    profile: str = "disabled"
    permissions: frozenset[str] = frozenset()
    imports: tuple[Boundary, ...] = ()
    limits: tuple[tuple[str, int], ...] = tuple(
        (name, values[0]) for name, values in LIMITS.items()
    )
    workspace_identity: tuple[int, int] | None = None

    def limit(self, name: str) -> int:
        return dict(self.limits)[name]

    def document(self) -> dict:
        return {
            "version": POLICY_VERSION,
            "revision": self.revision,
            "workspace": str(self.workspace),
            "workspace_identity": list(self.workspace_identity)
            if self.workspace_identity is not None
            else None,
            "profile": self.profile,
            "permissions": sorted(self.permissions),
            "imports": [
                {"path": str(scope.path), "kind": scope.kind, "identity": list(scope.identity)}
                for scope in self.imports
            ],
            "limits": dict(self.limits),
        }


def decode_policy(contents: bytes, workspace: Path) -> Policy:
    try:
        if len(contents) > 64 * 1024:
            raise ValueError
        raw = strict_json(contents.decode("utf-8"))
        if not isinstance(raw, dict) or raw.keys() != Policy(workspace).document().keys():
            raise ValueError
        if type(raw["version"]) is not int or raw["version"] != POLICY_VERSION:
            raise ValueError
        revision = raw["revision"]
        if (
            not isinstance(revision, str)
            or len(revision) != 32
            or any(char not in "0123456789abcdef" for char in revision)
        ):
            raise ValueError
        bound = lexical(raw["workspace"])
        if bound != workspace:
            raise AuthorizationError(
                "Policy belongs to a different workspace.", "resource_outside_scope"
            )
        profile = raw["profile"]
        permissions = raw["permissions"]
        if (
            profile not in PROFILES
            or not isinstance(permissions, list)
            or any(permission not in PERMISSIONS for permission in permissions)
        ):
            raise ValueError
        granted = frozenset(permissions)
        if len(granted) != len(permissions) or not recorded_profile(profile, granted):
            raise ValueError
        if not isinstance(raw["imports"], list) or len(raw["imports"]) > MAX_IMPORT_BOUNDARIES:
            raise ValueError
        imports = []
        for item in raw["imports"]:
            if item.keys() != {"path", "kind", "identity"} or item["kind"] not in {
                "file",
                "directory",
            }:
                raise ValueError
            identity = item["identity"]
            if (
                not isinstance(identity, list)
                or len(identity) != 2
                or any(type(n) is not int or n < 0 for n in identity)
            ):
                raise ValueError
            imports.append(Boundary(lexical(item["path"]), item["kind"], tuple(identity)))
        if len({scope.path for scope in imports}) != len(imports):
            raise ValueError
        limits = raw["limits"]
        if limits.keys() != LIMITS.keys() or any(
            type(limits[name]) is not int or not 1 <= limits[name] <= maximum
            for name, (_, maximum) in LIMITS.items()
        ):
            raise ValueError
        workspace_identity = raw["workspace_identity"]
        if profile == "disabled":
            if workspace_identity is not None:
                raise ValueError
        elif (
            not isinstance(workspace_identity, list)
            or len(workspace_identity) != 2
            or any(type(part) is not int or part < 0 for part in workspace_identity)
        ):
            raise ValueError
        return Policy(
            bound,
            revision,
            profile,
            granted,
            tuple(imports),
            tuple(sorted(limits.items())),
            tuple(workspace_identity) if workspace_identity is not None else None,
        )
    except AuthorizationError:
        raise
    except (AKBError, AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise invalid_policy() from None


class PolicyStore:
    """Persistence used only by trusted host setup and the local administrative CLI."""

    def __init__(self, config_file: Path, workspace: Path) -> None:
        self.path = config_file.with_name(config_file.name + ".permissions.json")
        self.workspace = lexical(workspace)

    def load(self) -> tuple[Revision | None, Policy]:
        try:
            revision, contents = snapshot(writable_target(self.path))
        except (AKBError, OSError):
            raise invalid_policy() from None
        if revision is None:
            return None, Policy(self.workspace)
        return revision, decode_policy(contents, self.workspace)

    def save(self, expected: Revision | None, policy: Policy) -> Policy:
        if policy.workspace != self.workspace:
            raise invalid_policy()
        identity = None
        if policy.profile != "disabled":
            boundary = Boundary.capture(self.workspace)
            if boundary.kind != "directory":
                raise invalid_policy()
            identity = boundary.identity
        policy = replace(policy, revision=uuid4().hex, workspace_identity=identity)
        data = (json_text(policy.document()) + "\n").encode("utf-8")
        validated = decode_policy(data, self.workspace)
        try:
            publish(self.path, expected, data, lock_name=POLICY_LOCK)
        except RequestError as error:
            field = "policy_changed" if error.code == "configuration_conflict" else "invalid_policy"
            raise AuthorizationError(
                "Policy could not be saved. Inspect it before retrying.", field
            ) from None
        return validated

    def reset(self) -> Policy:
        # Explicit administrative recovery can replace a malformed regular policy file.
        revision, _ = snapshot(writable_target(self.path))
        return self.save(revision, Policy(self.workspace))

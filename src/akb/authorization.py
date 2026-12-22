"""Trusted host setup and the only entry points for agent-controlled operations."""

import json
import os
import sqlite3
import time
from collections import OrderedDict, deque
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from uuid import uuid4

from akb import agent_execution, agent_queue, collections
from akb.access_paths import Boundary, outside, path_info
from akb.agent_operations import (
    Invocation,
    config_result,
    read_operation,
    reassess,
    safe_output,
    string,
    write_operation,
)
from akb.config import config_path
from akb.config_file import Revision, regular_target, writable_target
from akb.config_schema import InvalidConfiguration
from akb.config_service import ConfigurationService
from akb.errors import AKBError, RequestError
from akb.operations import OPERATIONS
from akb.paths import file_lock
from akb.permissions import POLICY_LOCK, AuthorizationError, PolicyStore, invalid_policy
from akb.queue_contracts import CONTRACTS
from akb.storage import now

APPROVAL_SECONDS = 120
MAX_TICKETS = 64
MAX_REQUEST_BYTES = 3 * 1024 * 1024
AUDIT_EVENTS = 256


@dataclass(frozen=True)
class Preview:
    operation: str
    arguments: str
    policy_revision: Revision
    target_revision: str
    database_identity: tuple[int, int]
    expires: float


@dataclass(frozen=True)
class Ticket:
    preview: Preview
    used: bool = False


class _Approvals:
    def __init__(self) -> None:
        self.lock = Lock()
        self.previews = OrderedDict()
        self.tickets = OrderedDict()

    @staticmethod
    def _remember(entries, value):
        key = uuid4().hex
        entries[key] = value
        if len(entries) > MAX_TICKETS:
            entries.popitem(last=False)
        return key

    def prepare(self, preview):
        with self.lock:
            return self._remember(self.previews, preview)

    def approve(self, key):
        with self.lock:
            proof = self.previews.pop(key, None)
            if proof is None:
                raise AuthorizationError(
                    "The preview is missing or already used.", "approval_mismatch"
                )
            self._check_expiry(proof)
            return self._remember(self.tickets, Ticket(proof))

    @staticmethod
    def _check_expiry(proof):
        if time.monotonic() >= proof.expires:
            raise AuthorizationError(
                "The approval expired. Make a fresh preview.", "approval_expired"
            )

    def verify(self, token, operation, arguments, revision) -> Preview:
        if not isinstance(token, str) or len(token) != 32:
            raise AuthorizationError(
                "This operation requires trusted approval.", "approval_required"
            )
        with self.lock:
            ticket = self.tickets.get(token)
            if ticket is None:
                raise AuthorizationError(
                    "The approval does not belong to this session.", "approval_mismatch"
                )
            if ticket.used:
                raise AuthorizationError("The approval was already consumed.", "approval_replayed")
            proof = ticket.preview
            self._check_expiry(proof)
            if (proof.operation, proof.arguments) != (operation, arguments):
                raise AuthorizationError(
                    "The approval does not match the requested operation or arguments.",
                    "approval_mismatch",
                )
            if proof.policy_revision != revision:
                raise AuthorizationError("The policy changed after approval.", "policy_changed")
            return proof

    def consume(self, token):
        with self.lock:
            ticket = self.tickets.get(token)
            if ticket is None or ticket.used:
                raise AuthorizationError("The approval can no longer be used.", "approval_replayed")
            self._check_expiry(ticket.preview)
            self.tickets[token] = replace(ticket, used=True)


class TrustedApprovals:
    """Server-side capability. An adapter must never hand this object to agent requests."""

    def __init__(self, approvals: _Approvals) -> None:
        self._approvals = approvals

    def approve(self, preview_id: str) -> str:
        return self._approvals.approve(preview_id)


def _canonical(arguments: dict) -> tuple[str, dict]:
    try:
        if type(arguments) is not dict or any(type(key) is not str for key in arguments):
            raise ValueError
        data = json.dumps(
            arguments, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(",", ":")
        )
        if len(data) > MAX_REQUEST_BYTES:
            raise RequestError(
                "The operation arguments exceed the request limit.", "operation_limit_exceeded"
            )
        return data, json.loads(data)
    except (TypeError, ValueError, RecursionError):
        raise RequestError("Use JSON-compatible operation arguments.", "invalid_request") from None


def _requirements(operation, args) -> frozenset[str]:
    spec = OPERATIONS[operation]
    required = set(spec.permissions)
    required.update(permission for key, permission in spec.conditional_permissions if key in args)
    return frozenset(required)


def evaluate(policy, operation, args) -> dict:
    """Describe permission eligibility. Resource and approval checks also run at invocation."""
    if not isinstance(operation, str) or operation not in OPERATIONS:
        return {"allowed": False, "code": "unknown_operation", "required": []}
    required = _requirements(operation, args)
    missing = required - policy.permissions
    if policy.profile == "disabled":
        code = "agent_disabled"
    elif missing:
        if "external.fetch" in missing:
            code = "external_access_denied"
        elif "destructive.execute" in missing:
            code = "destructive_operation_denied"
        else:
            code = "permission_denied"
    else:
        code = None if OPERATIONS[operation].agent else "operation_unavailable"
    return {
        "allowed": code is None,
        "code": code,
        "required": sorted(required),
        "missing": sorted(missing),
    }


def _denial(decision):
    code = decision["code"]
    if code == "unknown_operation":
        return AuthorizationError("Unknown agent operation.", code)
    if code == "agent_disabled":
        return AuthorizationError(
            "Agent access is disabled. Use local permissions administration.", code
        )
    if code == "operation_unavailable":
        return AuthorizationError(
            "This operation is available only through the direct local CLI.", code
        )
    missing = ", ".join(decision["missing"])
    return AuthorizationError(f"This operation requires {missing}. Review local permissions.", code)


class AgentGateway:
    """An in-process, session-scoped dispatcher. Request data grants no authority."""

    def __init__(self, file, settings, approvals):
        self._file = file
        self._settings = settings
        self._approvals = approvals
        self._workspace = None
        self._events = deque(maxlen=AUDIT_EVENTS)
        self._lock = Lock()
        self._execution = agent_execution.AgentExecution(self._policy, file)

    @property
    def consultation_policy(self) -> str:
        try:
            return self._settings.effective().agents.consultation_policy
        except (AKBError, OSError):
            return "explicit"

    def _policy(self):
        try:
            writable_target(self._file)
            config = self._settings.effective()
            store = PolicyStore(self._file, config.workspace)
            revision, policy = store.load()
            return config, store, revision, policy
        except InvalidConfiguration as error:
            if any(issue.get("key") == "ollama.endpoint" for issue in error.issues):
                raise AuthorizationError(
                    "The configured intelligence endpoint is outside the local boundary.",
                    "external_access_denied",
                ) from None
            raise AuthorizationError(
                "Agent configuration is invalid.", "invalid_configuration"
            ) from None
        except (AKBError, OSError) as error:
            if isinstance(error, AuthorizationError):
                raise
            raise invalid_policy() from None

    @contextmanager
    def _invoke_context(self, operation, args, binding):
        if operation not in OPERATIONS:
            raise AuthorizationError("Unknown agent operation.", "unknown_operation")
        config, store, revision, policy = self._policy()
        binding["revision"] = policy.revision or None
        permission = evaluate(policy, operation, args)
        binding["required"] = permission["required"]
        if not permission["allowed"]:
            raise _denial(permission)
        if set(args) - set(OPERATIONS[operation].arguments):
            raise RequestError(
                "Unknown operation arguments. Trust and approval are supplied by the host.",
                "invalid_request",
            )
        lock = store.path.with_name(POLICY_LOCK)
        with ExitStack() as stack:
            try:
                if regular_target(lock) is None:
                    raise invalid_policy()
                stack.enter_context(file_lock(lock, "Administrative policy is busy.", create=False))
            except AuthorizationError:
                raise
            except (AKBError, OSError):
                raise AuthorizationError(
                    "Policy could not be locked. Retry or inspect local permissions.", "policy_busy"
                ) from None
            current, fresh = store.load()
            if revision != current or policy != fresh:
                raise AuthorizationError(
                    "The agent policy changed. Retry the request.", "policy_changed"
                )
            if self._workspace is None:
                self._workspace = Boundary.capture(config.workspace)
            if (
                self._workspace.kind != "directory"
                or self._workspace.path != config.workspace
                or self._workspace.identity != fresh.workspace_identity
            ):
                raise outside()
            self._workspace.check()
            yield Invocation(config, self._settings, fresh, self._workspace, self._file), revision

    def discover(self) -> list[dict]:
        """Omit operations the current policy cannot invoke. Invocations always check again."""
        with self._lock:
            try:
                _, _, _, policy = self._policy()
            except AuthorizationError:
                return []
            results = []
            for name, operation in OPERATIONS.items():
                if evaluate(policy, name, {})["allowed"]:
                    found = operation.public(name)
                    found["maximum"] = policy.limit(operation.limit) if operation.limit else None
                    results.append(found)
            return results

    def audit_events(self) -> list[dict]:
        """Host inspection only. Arguments, targets, paths and returned content are excluded."""
        with self._lock:
            return [{**event, "required": list(event["required"])} for event in self._events]

    def preview(self, operation, arguments) -> dict:
        return self._request(operation, arguments, preview=True)

    def invoke(self, operation, arguments, *, approval: str | None = None) -> dict:
        result = self._request(operation, arguments, approval=approval)
        if operation in {"queue.start", "queue.acquire"}:
            self.resume_execution()
        return result

    def resume_execution(self) -> None:
        """Wake the worker for previously authorized requests when the local host starts."""
        self._execution.wake()

    def close(self) -> None:
        self._execution.close()

    @staticmethod
    def _collection_state(ctx, args):
        with ctx.read() as conn:
            found, stamp = collections.deletion_state(
                conn, string(args, "collection"), ctx.policy.limit("members")
            )
        info = path_info(ctx.config.database)
        return found, stamp, (info.st_dev, info.st_ino)

    def _request(self, operation, arguments, *, preview=False, approval=None):
        with self._lock:
            known = isinstance(operation, str) and operation in OPERATIONS
            audit = {
                "operation": operation if known else "unknown",
                "channel": "agent",
                "at": now(),
                "revision": None,
                "required": [],
                "decision": "denied",
            }
            try:
                if not known:
                    raise AuthorizationError("Unknown agent operation.", "unknown_operation")
                canonical, args = _canonical(arguments)
                with self._invoke_context(operation, args, audit) as (ctx, revision):
                    spec = OPERATIONS[operation]
                    if preview and not spec.preview:
                        raise RequestError(
                            "This operation has no agent preview.", "invalid_request"
                        )
                    if approval is not None and not spec.approval:
                        raise AuthorizationError(
                            "This operation does not accept approval tokens.", "approval_mismatch"
                        )
                    if operation == "collections.delete":
                        if preview:
                            item, stamp, identity = self._collection_state(ctx, args)
                            ticket = self._approvals.prepare(
                                Preview(
                                    operation,
                                    canonical,
                                    revision,
                                    stamp,
                                    identity,
                                    time.monotonic() + APPROVAL_SECONDS,
                                )
                            )
                            result = {
                                "collection": item,
                                "preview_id": ticket,
                                "approval_required": True,
                                "expires_in_seconds": APPROVAL_SECONDS,
                            }
                        else:
                            proof = self._approvals.verify(approval, operation, canonical, revision)
                            _, stamp, identity = self._collection_state(ctx, args)
                            if (stamp, identity) != (
                                proof.target_revision,
                                proof.database_identity,
                            ):
                                raise AuthorizationError(
                                    "The collection changed. Request a new preview.",
                                    "approval_stale",
                                )
                            self._approvals.consume(approval)
                            audit["approval"] = "consumed"
                            result = write_operation(ctx, operation, args, expected=stamp)
                    elif operation.startswith("config."):
                        result = config_result(ctx, operation, args, preview)
                    elif operation in {
                        "reassessment.plan",
                        "reassessment.execute",
                        "reassessment.resume",
                    }:
                        result = reassess(ctx, operation, args)
                    elif operation in {"queue.start", "queue.acquire"}:
                        CONTRACTS[operation].check(args)
                        result = self._execution.reserve(
                            ctx, args["job_id"], download=operation == "queue.acquire"
                        )
                    elif operation in CONTRACTS:
                        result = agent_queue.run(ctx, operation, args)
                    elif "db.write" in spec.effects:
                        result = write_operation(ctx, operation, args)
                    else:
                        result = read_operation(ctx, operation, args)
                    result = safe_output(result)
                    # The cap applies to read payloads. A successful write must not be reported
                    # as denied because its trusted service produced a large summary.
                    if (
                        preview
                        or "db.write" not in spec.effects
                        and "config.write" not in spec.effects
                    ) and (
                        len(json.dumps(result, ensure_ascii=True).encode("ascii"))
                        > ctx.policy.limit("response_bytes")
                    ):
                        raise RequestError(
                            "The response exceeds the authorized limit. Request a smaller page.",
                            "operation_limit_exceeded",
                        )
                    audit["decision"] = "preview" if preview else "allowed"
                    return result
            except RequestError as error:
                if not isinstance(error, AuthorizationError):
                    audit["decision"] = "rejected"
                audit["code"] = error.code
                raise
            except (
                AKBError,
                OSError,
                sqlite3.Error,
                TypeError,
                ValueError,
                KeyError,
                RecursionError,
            ):
                audit["decision"] = "failed"
                audit["code"] = "operation_failed"
                raise RequestError(
                    "The authorized service could not complete the operation.", "operation_failed"
                ) from None
            finally:
                self._events.append(audit)


def open_agent(
    path: Path | None = None, *, environ=None, overrides=None
) -> tuple[AgentGateway, TrustedApprovals]:
    """Bootstrap from host-controlled configuration. Keep the second result on the trusted side."""
    selected = config_path(path)
    settings = ConfigurationService(
        selected if path is not None else None,
        environ=dict(os.environ if environ is None else environ),
        overrides=overrides,
    )
    approvals = _Approvals()
    return AgentGateway(selected, settings, approvals), TrustedApprovals(approvals)

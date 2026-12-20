"""Reusable, owner-controlled client integration service for AKB skills and local MCP."""

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from types import MappingProxyType

from akb.config import config_path
from akb.config_file import reparse
from akb.errors import RequestError
from akb.process_control import no_console_options
from akb.skill_assets import SKILL_NAME, skill_files
from akb.storage import now

MANIFEST_VERSION = 1
MANIFEST_NAME = ".akb-agent-manifest.json"
MAX_CONFIG_BYTES = 256 * 1024
TOML_START = "# akb-managed-mcp-start"
TOML_END = "# akb-managed-mcp-end"
_TOML_BLOCK_RE = re.compile(r"\n?# akb-managed-mcp-start\n.*?# akb-managed-mcp-end\n?", re.DOTALL)


@dataclass(frozen=True)
class ClientSpec:
    id: str
    display_name: str
    executables: tuple[str, ...]
    config_format: str
    explicit_invocation_control: str
    aliases: tuple[str, ...] = ()

    def public(self) -> dict:
        return {
            "client": self.id,
            "display_name": self.display_name,
            "executables": list(self.executables),
            "config_format": self.config_format,
            "explicit_invocation_control": self.explicit_invocation_control,
            "scopes": ["project", "user"],
        }


CLIENTS = MappingProxyType(
    {
        "claude-code": ClientSpec(
            id="claude-code",
            display_name="Claude Code",
            executables=("claude",),
            config_format="json",
            explicit_invocation_control="SKILL.md frontmatter disable-model-invocation: true",
            aliases=("claude",),
        ),
        "codex": ClientSpec(
            id="codex",
            display_name="OpenAI Codex",
            executables=("codex",),
            config_format="toml",
            explicit_invocation_control="agents/openai.yaml policy.allow_implicit_invocation: false",
            aliases=("openai-codex",),
        ),
        "gemini-cli": ClientSpec(
            id="gemini-cli",
            display_name="Gemini CLI",
            executables=("gemini",),
            config_format="json",
            explicit_invocation_control="Standard SKILL.md metadata (client-level settings)",
            aliases=("gemini",),
        ),
        "antigravity": ClientSpec(
            id="antigravity",
            display_name="Antigravity",
            executables=("agy",),
            config_format="json",
            explicit_invocation_control="Standard SKILL.md metadata (progressive disclosure)",
            aliases=("agy",),
        ),
    }
)


def resolve_client(name: str) -> ClientSpec:
    normalized = name.strip().lower()
    if normalized in CLIENTS:
        return CLIENTS[normalized]
    for spec in CLIENTS.values():
        if normalized in spec.aliases:
            return spec
    supported = ", ".join(CLIENTS)
    raise RequestError(f"Unsupported client '{name}'. Choose from: {supported}.", "unknown_client")


def _akb_version() -> str:
    try:
        return version("agent-knowledge-base")
    except PackageNotFoundError:
        return "0.1.0"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _check_safe_path(path: Path) -> Path:
    resolved = path.expanduser()
    if ".." in resolved.parts:
        raise RequestError("Path traversal ('..') is not permitted.", "invalid_request")
    if not resolved.is_absolute():
        raise RequestError("Target path must be an absolute path.", "invalid_request")
    for ancestor in reversed(resolved.parents):
        if ancestor.exists():
            info = ancestor.lstat()
            if reparse(info) or not stat.S_ISDIR(info.st_mode):
                raise RequestError(
                    "Target ancestor must be a real directory without links.", "unsafe_path"
                )
    if resolved.exists() and reparse(resolved.lstat()):
        raise RequestError("Target path must not be a symlink or junction.", "unsafe_path")
    return resolved


def _scope_root(scope: str, target: Path | None) -> Path:
    if scope not in {"project", "user"}:
        raise RequestError("Scope must be 'project' or 'user'.", "invalid_request")
    if scope == "project":
        if target is None:
            raise RequestError(
                "Project scope requires an explicit --target directory.", "invalid_request"
            )
        root = _check_safe_path(target)
        if not root.is_dir():
            raise RequestError(
                "The target project directory must already exist.", "invalid_request"
            )
        return root
    # User scope uses the home directory (or explicit --target override for isolated testing).
    root = _check_safe_path(target if target is not None else Path.home())
    if not root.is_dir():
        raise RequestError("The target user directory must already exist.", "invalid_request")
    return root


def client_paths(client: ClientSpec, scope: str, root: Path) -> tuple[Path, Path, Path | None]:
    """Return (skill_dir, mcp_config_path, plugin_manifest_path_or_None)."""
    if client.id == "claude-code":
        if scope == "project":
            return root / ".claude" / "skills" / SKILL_NAME, root / ".mcp.json", None
        return root / ".claude" / "skills" / SKILL_NAME, root / ".claude.json", None
    if client.id == "codex":
        if scope == "project":
            return root / ".agents" / "skills" / SKILL_NAME, root / ".codex" / "config.toml", None
        return root / ".agents" / "skills" / SKILL_NAME, root / ".codex" / "config.toml", None
    if client.id == "gemini-cli":
        return (
            root / ".gemini" / "skills" / SKILL_NAME,
            root / ".gemini" / "settings.json",
            None,
        )
    if scope == "project":
        plugin_dir = root / ".agents" / "plugins" / SKILL_NAME
        skill_dir = root / ".agents" / "skills" / SKILL_NAME
        # Keep older managed plugins in place. New projects use the documented workspace file.
        if (skill_dir / MANIFEST_NAME).is_file() and (plugin_dir / "plugin.json").is_file():
            return skill_dir, plugin_dir / "mcp_config.json", plugin_dir / "plugin.json"
        return skill_dir, root / ".agents" / "mcp_config.json", None
    return (
        root / ".gemini" / "config" / "skills" / SKILL_NAME,
        root / ".gemini" / "config" / "mcp_config.json",
        None,
    )


def default_mcp_command(akb_config: Path, executable: Path | None = None) -> tuple[str, list[str]]:
    """Build explicit stdio command and argument array for the AKB MCP server."""
    cfg = _check_safe_path(config_path(akb_config).expanduser().absolute())
    if executable is not None:
        exe = _check_safe_path(executable)
        return str(exe), ["--config", str(cfg)]
    found = shutil.which("akb-mcp")
    if found:
        return found, ["--config", str(cfg)]
    return sys.executable, ["-m", "akb.mcp_server", "--config", str(cfg)]


def materialize_skill_files(client: ClientSpec) -> dict[str, bytes]:
    """Generate client-specific skill files from the single canonical package source."""
    canonical = skill_files()
    rendered: dict[str, bytes] = {}
    for rel, handle in canonical.items():
        text = handle.read_text(encoding="utf-8")
        if rel == "SKILL.md" and client.id == "claude-code":
            # Inject Claude Code explicit-only frontmatter without modifying canonical SKILL.md.
            lines = text.splitlines()
            end = lines.index("---", 1)
            lines.insert(end, "disable-model-invocation: true")
            text = "\n".join(lines) + "\n"
        rendered[rel] = text.encode("utf-8")
    if client.id == "codex":
        openai_yaml = (
            "interface:\n"
            '  display_name: "Agent Knowledge Base"\n'
            '  short_description: "Consult and manage your local AKB when explicitly requested."\n'
            "policy:\n"
            "  allow_implicit_invocation: false\n"
        )
        rendered["agents/openai.yaml"] = openai_yaml.encode("utf-8")
    return rendered


def _read_config_bytes(path: Path) -> bytes | None:
    if not path.exists():
        return None
    info = path.lstat()
    if reparse(info) or not stat.S_ISREG(info.st_mode):
        raise RequestError(
            "Client configuration must be a regular file without links.", "unsafe_path"
        )
    if info.st_size > MAX_CONFIG_BYTES:
        raise RequestError(
            "Client configuration exceeds the 256 KiB safety limit.", "operation_limit_exceeded"
        )
    return path.read_bytes()


def _parse_json_config(raw: bytes | None) -> dict:
    if raw is None or not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RequestError(
            "Existing JSON configuration is malformed or uses unsupported comments (JSONC); edit manually.",
            "unsupported_config_format",
        ) from None
    if not isinstance(data, dict):
        raise RequestError(
            "Existing JSON configuration must be a JSON object.", "unsupported_config_format"
        )
    return data


def _render_toml_entry(command: str, args: list[str]) -> str:
    quoted_cmd = json.dumps(command)
    quoted_args = ", ".join(json.dumps(item) for item in args)
    return (
        f"{TOML_START}\n"
        "[mcp_servers.akb]\n"
        f"command = {quoted_cmd}\n"
        f"args = [{quoted_args}]\n"
        f"{TOML_END}\n"
    )


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".akb-agent-", suffix=".tmp", dir=str(path.parent))
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _backup_file(path: Path) -> Path:
    stamp = now().replace(":", "").replace("-", "").replace("+", "_")
    backup = path.with_name(f"{path.name}.akb-backup-{stamp}")
    _atomic_write(backup, path.read_bytes())
    return backup


def _load_manifest(skill_dir: Path) -> dict | None:
    manifest_path = skill_dir / MANIFEST_NAME
    if not manifest_path.exists():
        return None
    raw = _read_config_bytes(manifest_path)
    if raw is None:
        return None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RequestError(
            "Existing AKB integration manifest is malformed.", "integration_conflict"
        ) from None
    if not isinstance(data, dict) or data.get("version") != MANIFEST_VERSION:
        raise RequestError("Unsupported AKB integration manifest version.", "integration_conflict")
    return data


def _has_mcp_entry(client: ClientSpec, mcp_path: Path) -> tuple[bool, bool]:
    """Return (entry_exists, is_managed_by_akb_marker_or_unknown)."""
    raw = _read_config_bytes(_check_safe_path(mcp_path))
    if raw is None:
        return False, False
    if client.config_format == "json":
        data = _parse_json_config(raw)
        servers = data.get("mcpServers")
        exists = isinstance(servers, dict) and "akb" in servers
        return exists, False
    # TOML
    try:
        text = raw.decode("utf-8")
        parsed = tomllib.loads(text)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        raise RequestError(
            "Existing TOML configuration is malformed.", "unsupported_config_format"
        ) from None
    servers = parsed.get("mcp_servers")
    exists = isinstance(servers, dict) and "akb" in servers
    managed = TOML_START in text and TOML_END in text
    return exists, managed


def detect_clients() -> list[dict]:
    """Read-only detection of installed target agent executables and versions."""
    results = []
    for spec in CLIENTS.values():
        found_path = None
        version_text = None
        for exe in spec.executables:
            located = shutil.which(exe)
            if located:
                found_path = located
                try:
                    proc = subprocess.run(
                        [located, "--version"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                        check=False,
                        **no_console_options(),
                    )
                    combined = (proc.stdout or proc.stderr or "").strip().splitlines()
                    version_text = combined[0].strip() if combined else "unknown"
                except (OSError, subprocess.SubprocessError):
                    version_text = "unavailable"
                break
        results.append(
            {
                "client": spec.id,
                "display_name": spec.display_name,
                "detected": found_path is not None,
                "executable": Path(found_path).name if found_path else None,
                "version": version_text,
            }
        )
    return results


def inspect_status(client_name: str, *, scope: str = "project", target: Path | None = None) -> dict:
    spec = resolve_client(client_name)
    root = _scope_root(scope, target)
    skill_dir, mcp_path, plugin_path = client_paths(spec, scope, root)
    _check_safe_path(skill_dir)
    manifest = _load_manifest(skill_dir)
    skill_exists = skill_dir.exists()
    mcp_exists, toml_marked = _has_mcp_entry(spec, mcp_path)

    modified_files: list[str] = []
    if manifest is not None:
        for rel, expected_hash in manifest.get("files", {}).items():
            candidate = _check_safe_path(skill_dir / rel)
            if not candidate.is_relative_to(skill_dir):
                raise RequestError("Invalid integration manifest path.", "integration_conflict")
            if not candidate.exists() or _sha256_bytes(candidate.read_bytes()) != expected_hash:
                modified_files.append(rel)

    conflicts: list[str] = []
    if skill_exists and manifest is None:
        conflicts.append("Existing unmanaged skill directory at destination.")
    if mcp_exists and manifest is None and not toml_marked:
        conflicts.append("Existing unmanaged 'akb' MCP server entry in client configuration.")
    if modified_files:
        conflicts.append(f"Managed skill files were modified locally: {', '.join(modified_files)}.")

    return {
        "client": spec.id,
        "scope": scope,
        "skill_dir": str(skill_dir),
        "mcp_config": str(mcp_path),
        "plugin_manifest": str(plugin_path) if plugin_path else None,
        "installed": manifest is not None and mcp_exists,
        "managed": manifest is not None,
        "skill_exists": skill_exists,
        "mcp_entry_exists": mcp_exists,
        "modified_files": modified_files,
        "conflicts": conflicts,
        "explicit_invocation_control": spec.explicit_invocation_control,
    }


def registration_status(
    client_name: str,
    akb_config: Path,
    *,
    scope: str,
    project: Path | None = None,
    user_root: Path | None = None,
) -> str:
    """Inspect settings without launching a client or changing its configuration."""
    spec = resolve_client(client_name)
    custom_home = {
        "claude-code": "CLAUDE_CONFIG_DIR",
        "codex": "CODEX_HOME",
        "gemini-cli": "GEMINI_CLI_HOME",
    }.get(spec.id)
    if user_root is None and custom_home and os.environ.get(custom_home):
        return "custom_settings"
    root = _scope_root(scope, project if scope == "project" else user_root)
    home = _scope_root("user", user_root)
    _, mcp_path, _ = client_paths(spec, scope, root)
    status = inspect_status(client_name, scope=scope, target=root)
    other_registration = False
    if scope == "project":
        _, user_mcp, _ = client_paths(spec, "user", home)
        other_registration = _has_mcp_entry(spec, user_mcp)[0]
    elif project is not None and project.is_absolute() and project.is_dir():
        project_root = _scope_root("project", project)
        _, project_mcp, _ = client_paths(spec, "project", project_root)
        other_registration = _has_mcp_entry(spec, project_mcp)[0]
    if spec.id == "claude-code":
        document = _parse_json_config(_read_config_bytes(_check_safe_path(home / ".claude.json")))
        projects = document.get("projects", {})
        if isinstance(projects, dict):
            other_registration |= any(
                isinstance(entry, dict)
                and isinstance(entry.get("mcpServers"), dict)
                and "akb" in entry["mcpServers"]
                for path, entry in projects.items()
                if scope == "user" or os.path.normcase(path) == os.path.normcase(str(root))
            )
    if spec.id == "antigravity" and scope == "project":
        direct = root / ".agents" / "mcp_config.json"
        legacy = root / ".agents" / "plugins" / SKILL_NAME / "mcp_config.json"
        other_registration |= _has_mcp_entry(spec, legacy if mcp_path == direct else direct)[0]
    if other_registration:
        return "scope_conflict"
    if status["conflicts"]:
        return "conflict"
    if not status["installed"]:
        return "not_configured"
    raw = _read_config_bytes(mcp_path)
    if spec.config_format == "json":
        entry = _parse_json_config(raw)["mcpServers"]["akb"]
    else:
        entry = tomllib.loads(raw.decode("utf-8"))["mcp_servers"]["akb"]
    if not isinstance(entry, dict) or not isinstance(entry.get("args"), list):
        return "conflict"
    args = entry["args"]
    try:
        existing = args[args.index("--config") + 1]
    except (IndexError, ValueError):
        return "conflict"
    if not isinstance(existing, str) or os.path.normcase(existing) != os.path.normcase(
        str(akb_config)
    ):
        return "different_workspace"
    return "configured"


def plan_integration(
    client_name: str,
    akb_config: Path,
    *,
    scope: str = "project",
    target: Path | None = None,
    executable: Path | None = None,
) -> dict:
    """Produce a deterministic, zero-write integration plan."""
    spec = resolve_client(client_name)
    root = _scope_root(scope, target)
    skill_dir, mcp_path, plugin_path = client_paths(spec, scope, root)
    status = inspect_status(spec.id, scope=scope, target=root)
    command, args = default_mcp_command(akb_config, executable=executable)
    materialized = materialize_skill_files(spec)

    files_to_create: list[str] = []
    files_to_replace: list[str] = []
    for rel in sorted(materialized):
        dest = skill_dir / rel
        if dest.exists():
            files_to_replace.append(str(dest))
        else:
            files_to_create.append(str(dest))

    files_to_modify: list[str] = []
    if mcp_path.exists():
        files_to_modify.append(str(mcp_path))
    else:
        files_to_create.append(str(mcp_path))
    if plugin_path is not None:
        if plugin_path.exists():
            files_to_replace.append(str(plugin_path))
        else:
            files_to_create.append(str(plugin_path))

    return {
        "client": spec.id,
        "display_name": spec.display_name,
        "scope": scope,
        "existing_status": status,
        "skill_destination": str(skill_dir),
        "mcp_registration": {
            "path": str(mcp_path),
            "format": spec.config_format,
            "server_name": SKILL_NAME,
            "command": command,
            "args": args,
        },
        "explicit_invocation_control": spec.explicit_invocation_control,
        "files_to_create": files_to_create,
        "files_to_modify": files_to_modify,
        "files_to_replace": files_to_replace,
        "backup_required": mcp_path.exists(),
        "conflicts": status["conflicts"],
        "approval_required": True,
        "note": "Client installation does not enable AKB permissions; enable a policy separately with 'akb permissions'.",
    }


def install_integration(
    client_name: str,
    akb_config: Path,
    *,
    scope: str = "project",
    target: Path | None = None,
    executable: Path | None = None,
) -> dict:
    """Apply an owner-approved, conflict-checked, idempotent integration."""
    spec = resolve_client(client_name)
    root = _scope_root(scope, target)
    plan = plan_integration(spec.id, akb_config, scope=scope, target=root, executable=executable)
    if plan["conflicts"]:
        raise RequestError(
            "Integration conflict detected: " + "; ".join(plan["conflicts"]), "integration_conflict"
        )

    skill_dir, mcp_path, plugin_path = client_paths(spec, scope, root)
    _check_safe_path(skill_dir)
    _check_safe_path(mcp_path)
    if plugin_path is not None:
        _check_safe_path(plugin_path)

    command = plan["mcp_registration"]["command"]
    args = plan["mcp_registration"]["args"]
    materialized = materialize_skill_files(spec)

    # Prepare updated MCP config bytes before touching disk.
    raw_mcp = _read_config_bytes(mcp_path)
    if spec.config_format == "json":
        data = _parse_json_config(raw_mcp)
        servers = data.get("mcpServers")
        if servers is None:
            servers = {}
        elif not isinstance(servers, dict):
            raise RequestError(
                "Client mcpServers field must be a JSON object.", "unsupported_config_format"
            )
        servers = dict(servers)
        servers[SKILL_NAME] = {"command": command, "args": args}
        updated_doc = dict(data)
        updated_doc["mcpServers"] = servers
        new_mcp_bytes = (json.dumps(updated_doc, indent=2, ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
    else:
        existing_text = raw_mcp.decode("utf-8") if raw_mcp is not None else ""
        cleaned = _TOML_BLOCK_RE.sub("", existing_text).rstrip()
        block = _render_toml_entry(command, args)
        new_text = (cleaned + "\n\n" + block) if cleaned else block
        try:
            tomllib.loads(new_text)
        except tomllib.TOMLDecodeError:
            raise RequestError(
                "Generated TOML configuration failed validation.", "operation_failed"
            ) from None
        new_mcp_bytes = new_text.encode("utf-8")

    backup_path = _backup_file(mcp_path) if mcp_path.exists() else None
    written_files: list[Path] = []
    try:
        # 1. Materialize skill files + manifest.
        file_hashes: dict[str, str] = {}
        for rel, content in sorted(materialized.items()):
            dest = skill_dir / rel
            _check_safe_path(dest)
            _atomic_write(dest, content)
            written_files.append(dest)
            file_hashes[rel] = _sha256_bytes(content)

        # 2. Write optional Antigravity project plugin manifest.
        if plugin_path is not None:
            plugin_doc = {
                "name": SKILL_NAME,
                "version": _akb_version(),
                "description": "AKB local permission-controlled MCP server integration.",
            }
            _atomic_write(plugin_path, (json.dumps(plugin_doc, indent=2) + "\n").encode("utf-8"))
            written_files.append(plugin_path)

        # 3. Write updated MCP config.
        _atomic_write(mcp_path, new_mcp_bytes)

        # 4. Write ownership manifest last.
        manifest = {
            "version": MANIFEST_VERSION,
            "client": spec.id,
            "scope": scope,
            "akb_version": _akb_version(),
            "mcp_config": str(mcp_path),
            "mcp_server": SKILL_NAME,
            "files": file_hashes,
        }
        manifest_path = skill_dir / MANIFEST_NAME
        _atomic_write(
            manifest_path, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
        )
    except BaseException:
        # Targeted rollback on failure.
        for item in reversed(written_files):
            item.unlink(missing_ok=True)
        if backup_path is not None and backup_path.exists():
            _atomic_write(mcp_path, backup_path.read_bytes())
        raise

    return {
        "installed": True,
        "client": spec.id,
        "scope": scope,
        "skill_dir": str(skill_dir),
        "mcp_config": str(mcp_path),
        "backup": str(backup_path) if backup_path else None,
        "files_written": len(file_hashes),
        "explicit_invocation_control": spec.explicit_invocation_control,
    }


def uninstall_integration(
    client_name: str, *, scope: str = "project", target: Path | None = None
) -> dict:
    """Remove only AKB-managed skill files and the AKB MCP server entry."""
    spec = resolve_client(client_name)
    root = _scope_root(scope, target)
    skill_dir, mcp_path, plugin_path = client_paths(spec, scope, root)
    status = inspect_status(spec.id, scope=scope, target=root)

    if not status["managed"]:
        if status["skill_exists"] or status["mcp_entry_exists"]:
            raise RequestError(
                "Existing integration is not AKB-managed; remove it manually.",
                "integration_conflict",
            )
        return {
            "uninstalled": False,
            "client": spec.id,
            "scope": scope,
            "message": "No AKB-managed integration was found.",
        }
    if status["modified_files"]:
        raise RequestError(
            "Managed skill files were modified locally; refusing to delete user edits: "
            + ", ".join(status["modified_files"]),
            "integration_conflict",
        )

    manifest = _load_manifest(skill_dir)
    assert manifest is not None
    backup_path = None

    # 1. Remove only the AKB MCP server entry from client config.
    raw_mcp = _read_config_bytes(mcp_path)
    if raw_mcp is not None:
        backup_path = _backup_file(mcp_path)
        if spec.config_format == "json":
            data = _parse_json_config(raw_mcp)
            servers = data.get("mcpServers")
            if isinstance(servers, dict) and SKILL_NAME in servers:
                servers = dict(servers)
                servers.pop(SKILL_NAME, None)
                updated = dict(data)
                if servers:
                    updated["mcpServers"] = servers
                else:
                    updated.pop("mcpServers", None)
                if updated:
                    _atomic_write(
                        mcp_path,
                        (json.dumps(updated, indent=2, ensure_ascii=False) + "\n").encode("utf-8"),
                    )
                else:
                    mcp_path.unlink(missing_ok=True)
        else:
            existing_text = raw_mcp.decode("utf-8")
            cleaned = _TOML_BLOCK_RE.sub("", existing_text).strip()
            if cleaned:
                new_text = cleaned + "\n"
                tomllib.loads(new_text)
                _atomic_write(mcp_path, new_text.encode("utf-8"))
            else:
                mcp_path.unlink(missing_ok=True)

    # 2. Remove managed plugin manifest if present.
    if plugin_path is not None and plugin_path.exists():
        plugin_path.unlink(missing_ok=True)
        try:
            plugin_path.parent.rmdir()
        except OSError:
            pass

    # 3. Remove managed skill files and manifest, pruning empty dirs only.
    for rel in sorted(manifest.get("files", {}), reverse=True):
        target_file = skill_dir / rel
        target_file.unlink(missing_ok=True)
        parent = target_file.parent
        while parent != skill_dir:
            try:
                parent.rmdir()
            except OSError:
                break
            parent = parent.parent
    (skill_dir / MANIFEST_NAME).unlink(missing_ok=True)
    try:
        skill_dir.rmdir()
    except OSError:
        pass

    return {
        "uninstalled": True,
        "client": spec.id,
        "scope": scope,
        "skill_dir": str(skill_dir),
        "mcp_config": str(mcp_path),
        "backup": str(backup_path) if backup_path else None,
    }

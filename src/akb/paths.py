import hashlib
import os
import re
import stat
import time
from contextlib import contextmanager
from pathlib import Path

from akb.errors import AKBError

SHORTCODE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SOURCE_ID = re.compile(
    r"instagram-(?:[a-f0-9]{2}){1,64}"
    r"|instagram-share-[a-f0-9]{24}"
    r"|manual-[a-f0-9]{24}"
    r"|tiktok-(?:[0-9]{1,32}|short-[a-f0-9]{24})"
    r"|github-[a-f0-9]{24}"
    r"|web-[a-f0-9]{24}"
)
# Windows reports a changed location for a file that another process is deleting, such as a SQLite
# journal. The whole check is repeated, so a real redirect is still refused.
RESOLVE_ATTEMPTS = 12


def source_key(shortcode: str) -> str:
    if not SHORTCODE.fullmatch(shortcode):
        raise AKBError("Invalid Instagram shortcode.")
    # Instagram IDs are case-sensitive, including on case-insensitive filesystems.
    return f"instagram-{shortcode.encode('ascii').hex()}"


def hashed_source_key(prefix: str, canonical: str) -> str:
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}-{digest}"


def source_platform(post: dict) -> str | None:
    """Return the platform of a stored source, or None when nothing establishes it.

    Instagram exports imported before v0.1.2 have no platform. Their ID proves it, because AKB
    derives it from the shortcode.
    """
    if named := post.get("platform"):
        return named
    shortcode = post.get("shortcode")
    if isinstance(shortcode, str) and SHORTCODE.fullmatch(shortcode):
        return "instagram" if post.get("id") == source_key(shortcode) else None
    return None


def supported_video(post: dict) -> bool:
    """Whether a source is a video that AKB can download. A short link needs its address first."""
    platform, kind = source_platform(post), post.get("kind")
    return (platform == "instagram" and kind == "reel") or (
        platform == "tiktok" and kind == "video" and post.get("identity_resolved", True)
    )


def expected_key(post: dict) -> str:
    """Return the ID that a stored source must have. Most Instagram IDs derive from a shortcode."""
    key = post.get("id", "")
    if post.get("platform", "instagram") != "instagram" or key.startswith("instagram-share-"):
        return key
    if "platform" not in post and "shortcode" not in post:
        return key
    return source_key(post["shortcode"])


def linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


class LockBusy(AKBError):
    """The OS denied a nonblocking lock request."""


@contextmanager
def file_lock(path: Path, busy_message: str, *, create: bool = True):
    """Keep a lock on a stable file. The OS releases it when the handle closes."""
    with path.open("a+b" if create else "r+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LockBusy(busy_message) from None
        yield


def managed_file(root: Path, relative: str) -> Path:
    """Resolve a stored relative path one component at a time, refusing links and traversal."""
    path = root
    for part in relative.split("/"):
        path = managed_child(path, part)
    return path


def managed_child(parent: Path, name: str) -> Path:
    if name in {"", ".", ".."} or Path(name).name != name:
        raise AKBError("Expected one managed path component.")
    if os.name == "nt" and (
        re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        or name != name.rstrip(" .")
        or (
            os.path.isreserved(name) if hasattr(os.path, "isreserved") else Path(name).is_reserved()
        )
    ):
        raise AKBError("Invalid Windows managed path component.")
    child = parent / name
    for _ in range(RESOLVE_ATTEMPTS):
        try:
            metadata = child.lstat()
        except FileNotFoundError:
            pass
        else:
            junction_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
            if (
                stat.S_ISLNK(metadata.st_mode)
                or getattr(metadata, "st_reparse_tag", 0) == junction_tag
            ):
                raise AKBError("Managed paths cannot be symbolic links or junctions.")
        if child.resolve() == parent.resolve() / name:
            return child
        time.sleep(0.002)
    raise AKBError("Managed paths cannot redirect outside their expected location.")

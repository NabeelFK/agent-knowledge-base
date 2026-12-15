import re
import stat
from pathlib import Path

from akb.errors import AKBError

SHORTCODE = re.compile(r"[A-Za-z0-9_-]{1,64}")
SOURCE_ID = re.compile(r"instagram-(?:[a-f0-9]{2}){1,64}|manual-[a-f0-9]{24}")


def source_key(shortcode: str) -> str:
    if not SHORTCODE.fullmatch(shortcode):
        raise AKBError("Invalid Instagram shortcode.")
    # Instagram IDs are case-sensitive, including on case-insensitive filesystems.
    return f"instagram-{shortcode.encode('ascii').hex()}"


def linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def managed_file(root: Path, relative: str) -> Path:
    """Resolve a stored relative path one component at a time, refusing links and traversal."""
    path = root
    for part in relative.split("/"):
        path = managed_child(path, part)
    return path


def managed_child(parent: Path, name: str) -> Path:
    if name in {"", ".", ".."} or Path(name).name != name:
        raise AKBError("Expected one managed path component.")
    child = parent / name
    try:
        metadata = child.lstat()
    except FileNotFoundError:
        pass
    else:
        junction_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", None)
        if stat.S_ISLNK(metadata.st_mode) or getattr(metadata, "st_reparse_tag", 0) == junction_tag:
            raise AKBError("Managed paths cannot be symbolic links or junctions.")
    if child.resolve() != parent.resolve() / name:
        raise AKBError("Managed paths cannot redirect outside their expected location.")
    return child

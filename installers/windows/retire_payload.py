"""Remove files known to an old installer. Keep anything the user added."""

import json
import stat
import sys
from pathlib import Path
from time import time_ns

REPARSE_POINT = 0x400


def unlink_previous(install_root: Path) -> None:
    previous = install_root / "previous"
    if not previous.exists():
        return
    assert_regular(previous, directory=True)
    marker = previous / "akb-install.marker"
    manifest = previous / "owned-files.json"
    assert_regular(marker)
    assert_regular(manifest)
    if marker.read_text(encoding="ascii") != "AKB installer payload\n":
        raise ValueError("Unknown previous payload.")
    paths = json.loads(manifest.read_text(encoding="utf-8"))
    targets = []
    directories = set()
    for name in paths:
        rel = Path(name)
        if not rel.parts or any(part in {".", ".."} for part in rel.parts) or rel.anchor:
            raise ValueError("Invalid payload manifest.")
        target = previous / rel
        for folder in target.parents:
            if folder == previous:
                break
            if folder.exists():
                assert_regular(folder, directory=True)
                directories.add(folder)
        if target.exists():
            assert_regular(target)
            targets.append(target)
    for target in targets:
        target.unlink()
    for folder in sorted(directories, key=lambda path: -len(path.parts)):
        if not any(folder.iterdir()):
            folder.rmdir()
    manifest.unlink()
    marker.unlink()
    if any(previous.iterdir()):
        previous.rename(install_root / f"preserved-{time_ns()}")
    else:
        previous.rmdir()


def assert_regular(path, *, directory=False):
    info = path.lstat()
    if getattr(info, "st_file_attributes", 0) & REPARSE_POINT or path.is_symlink():
        raise ValueError("The previous payload contains a redirected path.")
    if not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)):
        raise ValueError("The previous payload contains an unexpected file type.")


if __name__ == "__main__":
    try:
        unlink_previous(Path(sys.argv[1]))
    except (OSError, ValueError):
        raise SystemExit(1) from None

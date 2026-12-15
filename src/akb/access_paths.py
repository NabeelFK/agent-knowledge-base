"""Filesystem boundaries for explicitly approved agent imports and registered files."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from akb.config_file import reparse, signature
from akb.config_schema import local_path
from akb.errors import RequestError


def outside() -> RequestError:
    return RequestError(
        "The file or directory is outside the authorized scope.", "resource_outside_scope"
    )


def lexical(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts:
        raise outside()
    try:
        local_path(str(path), Path.cwd(), resolve=False)
    except (ValueError, OSError, RuntimeError):
        raise outside() from None
    return path


def path_info(path: Path) -> os.stat_result:
    try:
        for parent in reversed(path.parents):
            info = parent.lstat()
            if reparse(info) or not stat.S_ISDIR(info.st_mode):
                raise outside()
        info = path.lstat()
        if reparse(info):
            raise outside()
        return info
    except OSError:
        raise outside() from None


@dataclass(frozen=True)
class Boundary:
    path: Path
    kind: str
    identity: tuple[int, int]

    @classmethod
    def capture(cls, value: str | Path) -> "Boundary":
        path = lexical(value)
        info = path_info(path)
        if stat.S_ISDIR(info.st_mode):
            kind = "directory"
        elif stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
            kind = "file"
        else:
            raise outside()
        return cls(path, kind, (info.st_dev, info.st_ino))

    def check(self) -> None:
        if self != self.capture(self.path):
            raise outside()

    def covers(self, path: Path) -> bool:
        return path == self.path or (self.kind == "directory" and self.path in path.parents)


def allowed_import(value: str, boundaries: tuple[Boundary, ...]) -> tuple[Path, Boundary]:
    path = lexical(value)
    for boundary in boundaries:
        if boundary.covers(path):
            boundary.check()
            info = path_info(path)
            if stat.S_ISREG(info.st_mode) and info.st_nlink == 1:
                return path, boundary
    raise outside()


def opened_identity(info: os.stat_result) -> tuple:
    # Windows pathname and descriptor APIs can report different creation times.
    return info.st_dev, info.st_ino, info.st_mode, info.st_size, info.st_mtime_ns, info.st_nlink


def read_bounded(path: Path, boundary: Boundary, limit: int, *, hard_links=False) -> bytes:
    """Operate on a verified descriptor, checking the path again before returning bytes."""
    boundary.check()
    if not boundary.covers(path):
        raise outside()
    before = path_info(path)
    if not stat.S_ISREG(before.st_mode) or (not hard_links and before.st_nlink != 1):
        raise outside()
    if before.st_size > limit:
        raise RequestError(
            "The file exceeds the authorized size limit.", "operation_limit_exceeded"
        )
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags | getattr(os, "O_BINARY", 0)), "rb") as handle:
            opened = os.fstat(handle.fileno())
            if opened_identity(opened) != opened_identity(before):
                raise outside()
            data = handle.read(limit + 1)
            if signature(os.fstat(handle.fileno())) != signature(opened):
                raise outside()
        boundary.check()
        if signature(path_info(path)) != signature(before):
            raise outside()
    except OSError:
        raise outside() from None
    if len(data) > limit:
        raise RequestError(
            "The file exceeds the authorized size limit.", "operation_limit_exceeded"
        )
    return data

"""Filesystem operations for explicit, previewed configuration writes."""

import hashlib
import os
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path

from akb.config import read_config
from akb.config_schema import local_path
from akb.errors import AKBError, RequestError
from akb.paths import file_lock

LOCK_NAME = ".akb-config.lock"


@dataclass(frozen=True)
class Revision:
    metadata: tuple
    digest: str

    @property
    def read_only(self) -> bool:
        return not self.metadata[2] & (stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


def reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def writable_target(path: Path) -> Path:
    try:
        path = path.expanduser().absolute()
        if ".." in path.parts or not path.name or path.name.casefold() == LOCK_NAME:
            raise ValueError
        # Check the lexical path before walking it so Windows device and UNC
        # targets cannot reach the filesystem through a configuration write.
        local_path(str(path), Path.cwd(), resolve=False)
    except (ValueError, RuntimeError, OSError):
        raise RequestError("Use a safe local configuration file path.") from None
    for parent in reversed(path.parents):
        try:
            info = parent.lstat()
        except FileNotFoundError:
            raise RequestError("The configuration parent directory must already exist.") from None
        if reparse(info) or not stat.S_ISDIR(info.st_mode):
            raise RequestError("Configuration directories must be real directories without links.")
    regular_target(path)
    return path


def regular_target(path: Path) -> os.stat_result | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if reparse(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RequestError("Configuration writes require a regular file without links.")
    return info


def signature(info: os.stat_result) -> tuple:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def snapshot(path: Path) -> tuple[Revision | None, bytes]:
    before = regular_target(path)
    if before is None:
        return None, b""
    contents = read_config(path, allow_missing=True)
    after = regular_target(path)
    if contents is None or after is None or signature(before) != signature(after):
        raise conflict()
    return Revision(signature(after), hashlib.sha256(contents).hexdigest()), contents


def conflict() -> RequestError:
    return RequestError(
        "Configuration changed after it was read. Prepare a new preview.", "configuration_conflict"
    )


def preserve_access(source: Path, target: Path, fd: int, info: os.stat_result) -> None:
    if os.name == "nt":
        # Copy the owner, group and DACL onto the empty staging file first.
        # Use a native API with wide paths and fail before publishing on error.
        import ctypes
        from ctypes import wintypes

        api = ctypes.WinDLL("advapi32", use_last_error=True)
        read_security = api.GetFileSecurityW
        read_security.argtypes = [
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        write_security = api.SetFileSecurityW
        write_security.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.LPVOID]
        owner_group_dacl = 0x7

        def security_descriptor(path: Path):
            needed = wintypes.DWORD()
            read_security(str(path), owner_group_dacl, None, 0, ctypes.byref(needed))
            if not needed.value:
                raise ctypes.WinError(ctypes.get_last_error())
            descriptor = ctypes.create_string_buffer(needed.value)
            if not read_security(
                str(path), owner_group_dacl, descriptor, len(descriptor), ctypes.byref(needed)
            ):
                raise ctypes.WinError(ctypes.get_last_error())
            return descriptor

        descriptor = security_descriptor(source)
        if descriptor.raw == security_descriptor(target).raw:
            return
        # The control word of a self-relative security descriptor follows its
        # revision and padding bytes. Retain the DACL's inheritance protection.
        protected = int.from_bytes(descriptor.raw[2:4], "little") & 0x1000
        inheritance = 0x80000000 if protected else 0x20000000
        if not write_security(str(target), owner_group_dacl | inheritance, descriptor):
            raise ctypes.WinError(ctypes.get_last_error())
    else:
        staged = os.fstat(fd)
        if (staged.st_uid, staged.st_gid) != (info.st_uid, info.st_gid):
            os.fchown(fd, info.st_uid, info.st_gid)
        os.fchmod(fd, stat.S_IMODE(info.st_mode))
        if hasattr(os, "listxattr"):
            for name in os.listxattr(source):
                os.setxattr(fd, name, os.getxattr(source, name))


def publish(
    path: Path, expected: Revision | None, contents: bytes, *, lock_name: str = LOCK_NAME
) -> None:
    path = writable_target(path)
    lock = path.with_name(lock_name)
    regular_target(lock)
    try:
        with file_lock(lock, "Another configuration writer is active in this directory."):
            path = writable_target(path)
            actual, _ = snapshot(path)
            if actual != expected:
                raise conflict()
            info = regular_target(path)
            if (None if info is None else signature(info)) != (
                None if expected is None else expected.metadata
            ):
                raise conflict()
            if info is not None:
                if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_ENCRYPTED:
                    raise AKBError("Edit an encrypted configuration file directly.")
                # Replacement could otherwise bypass the source mode on POSIX.
                if expected.read_only:
                    raise AKBError("Configuration file is read-only.")
                with path.open("r+b"):
                    pass
            with tempfile.NamedTemporaryFile(
                mode="wb", dir=path.parent, prefix=".akb-config-", suffix=".tmp", delete=False
            ) as handle:
                staged = Path(handle.name)
                try:
                    if info is not None:
                        preserve_access(path, staged, handle.fileno(), info)
                    handle.write(contents)
                    handle.flush()
                    os.fsync(handle.fileno())
                    handle.close()
                    writable_target(path)
                    if snapshot(path)[0] != expected:
                        raise conflict()
                    if expected is None:
                        # Link publication atomically refuses a newly created destination.
                        try:
                            if os.name == "nt":
                                staged.rename(path)
                            else:
                                os.link(staged, path)
                        except FileExistsError:
                            raise conflict() from None
                    else:
                        os.replace(staged, path)
                    if os.name != "nt":
                        parent_fd = os.open(path.parent, os.O_RDONLY)
                        try:
                            os.fsync(parent_fd)
                        finally:
                            os.close(parent_fd)
                finally:
                    handle.close()
                    staged.unlink(missing_ok=True)
    except OSError:
        raise AKBError(
            "Could not save configuration. Check file permissions and available space."
        ) from None

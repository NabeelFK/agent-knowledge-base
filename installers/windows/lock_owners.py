"""Report possible AKB folder users after a failed rename. Never print command lines."""

import ctypes
import sys
from ctypes import wintypes
from pathlib import Path

HOSTS = {
    "codex.exe": "Codex",
    "claude.exe": "Claude Code",
    "antigravity.exe": "Antigravity",
    "code.exe": "VS Code",
    "cursor.exe": "Cursor",
}


class ProcessEntry(ctypes.Structure):
    _fields_ = [
        ("size", wintypes.DWORD),
        ("usage", wintypes.DWORD),
        ("pid", wintypes.DWORD),
        ("heap", ctypes.c_size_t),
        ("module", wintypes.DWORD),
        ("threads", wintypes.DWORD),
        ("parent", wintypes.DWORD),
        ("priority", wintypes.LONG),
        ("flags", wintypes.DWORD),
        ("name", wintypes.WCHAR * 260),
    ]


def processes():
    import pywintypes
    import win32api
    import win32process

    kernel = ctypes.WinDLL("kernel32")
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = wintypes.HANDLE(kernel.CreateToolhelp32Snapshot(2, 0))
    entry = ProcessEntry()
    entry.size = ctypes.sizeof(entry)
    rows = {}
    buffer = ctypes.create_unicode_buffer(32768)
    try:
        more = kernel.Process32FirstW(snapshot, ctypes.byref(entry))
        while more:
            try:
                handle = win32api.OpenProcess(0x1000, False, entry.pid)
                try:
                    size = wintypes.DWORD(len(buffer))
                    if not kernel.QueryFullProcessImageNameW(
                        wintypes.HANDLE(int(handle)), 0, buffer, ctypes.byref(size)
                    ):
                        raise ctypes.WinError()
                    image = Path(buffer.value)
                    start = win32process.GetProcessTimes(handle)["CreationTime"]
                    rows[entry.pid] = (entry.parent, image, start)
                finally:
                    handle.Close()
            except (OSError, pywintypes.error):
                pass
            more = kernel.Process32NextW(snapshot, ctypes.byref(entry))
    finally:
        kernel.CloseHandle(snapshot)
    return rows


def owners(payload, rows):
    for pid, (parent, image, start) in rows.items():
        if not image.is_relative_to(payload):
            continue
        name = "AKB Setup" if image.name.lower() == "akb.setup.exe" else "AKB runtime"
        for _ in range(8):
            if parent not in rows or rows[parent][2] > start:
                break
            parent, ancestor, start = rows[parent]
            if host := HOSTS.get(ancestor.name.lower()):
                name = f"{host} (check AKB MCP sessions)"
                break
        yield f"{name}, PID {pid}"


if __name__ == "__main__":
    active = list(owners(Path(sys.argv[1]), processes()))
    if active:
        print("Possible folder users: " + ", ".join(active[:8]))

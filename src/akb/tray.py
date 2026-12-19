"""Lightweight optional system tray / menu bar utility for AKB.

Windows uses a built-in Python stdlib ctypes Win32 tray backend (zero external dependencies).
macOS and Linux lazy-import the optional ``[tray]`` extra (``pystray`` + ``Pillow``).
CLI, MCP, and headless operation always remain fully independent of this utility.
"""

from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path
from typing import Any

from akb import tray_state
from akb.config import Config, config_path, load_config
from akb.credentials import claim_environment
from akb.errors import AKBError
from akb.queries import add_json, emit

TRAY_INSTALL_HINT = (
    "Optional cross-platform tray support is not installed. Install it with: "
    'pip install "agent-knowledge-base[tray]"'
)


def add_tray_parser(commands) -> None:
    tray = commands.add_parser(
        "tray",
        help="Run or inspect the optional lightweight system tray / menu bar status utility",
    )
    tray.add_argument(
        "--backend",
        choices=("auto", "windows", "pystray"),
        default="auto",
        help="Tray icon backend (auto uses built-in Win32 ctypes on Windows, pystray on macOS/Linux)",
    )
    add_json(tray)
    sub = tray.add_subparsers(dest="tray_action")
    st = sub.add_parser("status", help="Inspect the same live status snapshot headless (no GUI)")
    add_json(st)


def load_pystray():
    """Lazy-import optional pystray and Pillow only when that backend is selected."""
    try:
        import pystray
        from PIL import Image, ImageDraw
    except ImportError:
        raise AKBError(TRAY_INSTALL_HINT) from None
    return pystray, Image, ImageDraw


def status_color(status: dict[str, Any]) -> tuple[int, int, int]:
    """Return an RGB indicator color for running (green), paused/attention (amber), or stopped (gray)."""
    mon = status["monitor"]["state"]
    blocked = int(status["queue"].get("blocked", 0))
    tg_state = status["telegram"].get("state")
    ext = status.get("unattended_external") or {}
    ext_limited = bool(ext.get("daily_limit_reached") or ext.get("failure_limit_reached"))
    if (
        mon == "running"
        and blocked == 0
        and not ext_limited
        and tg_state not in {"cooldown", "error"}
    ):
        return (46, 160, 67)
    if mon in {"running", "paused"}:
        return (217, 145, 22)
    return (128, 134, 142)


def _build_pystray_image(Image, ImageDraw, rgb: tuple[int, int, int]):
    image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)
    draw.ellipse((6, 6, 58, 58), fill=(*rgb, 255), outline=(255, 255, 255, 220), width=4)
    return image


def run_pystray(config_file: Path | None, *, overrides: dict[str, Any] | None = None) -> int:
    """Run the optional cross-platform pystray menu bar / system tray utility."""
    pystray, Image, ImageDraw = load_pystray()
    resolved_cfg = config_path(config_file)
    stop_event = threading.Event()
    state_holder: dict[str, Any] = {"last": None}

    def refresh_snapshot() -> dict[str, Any]:
        cfg = load_config(resolved_cfg if resolved_cfg.exists() else None, overrides=overrides)
        return tray_state.collect_status(cfg, resolved_cfg)

    def make_menu(icon):
        snap = state_holder["last"] or refresh_snapshot()
        items = []
        for entry in tray_state.menu_items(snap):
            if entry.get("separator"):
                items.append(pystray.Menu.SEPARATOR)
                continue
            action_id = entry["id"]
            if action_id == "quit":
                items.append(
                    pystray.MenuItem(
                        entry["label"],
                        lambda _icon, _item: (stop_event.set(), _icon.stop()),
                    )
                )
            elif not entry.get("enabled", True):
                items.append(pystray.MenuItem(entry["label"], None, enabled=False))
            else:

                def _handler(_icon, _item, aid=action_id):
                    try:
                        tray_state.perform_action(aid, resolved_cfg, overrides=overrides)
                    except AKBError:
                        pass
                    _sync_icon(_icon)

                checked = (
                    (lambda _item, val=bool(entry["checked"]): val) if "checked" in entry else None
                )
                items.append(pystray.MenuItem(entry["label"], _handler, checked=checked))
        return pystray.Menu(*items)

    def _sync_icon(icon) -> None:
        prev = state_holder["last"]
        curr = refresh_snapshot()
        state_holder["last"] = curr
        icon.title = tray_state.format_tooltip(curr)[:127]
        icon.icon = _build_pystray_image(Image, ImageDraw, status_color(curr))
        icon.menu = make_menu(icon)
        icon.update_menu()
        for title, message in tray_state.detect_notifications(prev, curr):
            try:
                icon.notify(message, title)
            except Exception:
                pass

    initial = refresh_snapshot()
    state_holder["last"] = initial
    icon = pystray.Icon(
        "agent-knowledge-base",
        _build_pystray_image(Image, ImageDraw, status_color(initial)),
        tray_state.format_tooltip(initial)[:127],
    )
    icon.menu = make_menu(icon)

    def poll_loop() -> None:
        while not stop_event.wait(max(1, int((state_holder["last"] or initial)["poll_seconds"]))):
            try:
                _sync_icon(icon)
            except Exception:
                pass

    def setup_icon(active_icon) -> None:
        active_icon.visible = True
        thread = threading.Thread(target=poll_loop, daemon=True)
        thread.start()

    try:
        icon.run(setup=setup_icon)
    finally:
        stop_event.set()
    return 0


def run_windows_tray(
    config_file: Path | None,
    *,
    overrides: dict[str, Any] | None = None,
    _auto_quit_ms: int | None = None,
) -> int:
    """Built-in native Windows system tray using Python stdlib ctypes (zero external deps)."""
    if sys.platform != "win32":
        raise AKBError("The native Windows tray backend is only available on Windows.")

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32
    gdi32 = ctypes.windll.gdi32

    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_COMMAND = 0x0111
    WM_TIMER = 0x0113
    WM_USER = 0x0400
    WM_TRAYICON = WM_USER + 20
    WM_REFRESH = WM_USER + 21
    WM_RBUTTONUP = 0x0205
    WM_LBUTTONUP = 0x0202
    WM_CONTEXTMENU = 0x007B

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002
    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    NIF_INFO = 0x00000010
    NIIF_INFO = 0x00000001

    MF_STRING = 0x0000
    MF_SEPARATOR = 0x0800
    MF_GRAYED = 0x0001
    MF_CHECKED = 0x0008
    TPM_RIGHTBUTTON = 0x0002
    TPM_RETURNCMD = 0x0100
    IDI_APPLICATION = ctypes.c_void_p(32512)

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(
        LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM
    )

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HICON),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
        ]

    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wintypes.BOOL),
            ("xHotspot", wintypes.DWORD),
            ("yHotspot", wintypes.DWORD),
            ("hbmMask", wintypes.HBITMAP),
            ("hbmColor", wintypes.HBITMAP),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
        _fields_ = [
            ("biSize", wintypes.DWORD),
            ("biWidth", wintypes.LONG),
            ("biHeight", wintypes.LONG),
            ("biPlanes", wintypes.WORD),
            ("biBitCount", wintypes.WORD),
            ("biCompression", wintypes.DWORD),
            ("biSizeImage", wintypes.DWORD),
            ("biXPelsPerMeter", wintypes.LONG),
            ("biYPelsPerMeter", wintypes.LONG),
            ("biClrUsed", wintypes.DWORD),
            ("biClrImportant", wintypes.DWORD),
        ]

    # Explicit 64-bit-safe prototypes for every Win32 handle-bearing function.
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    user32.DefWindowProcW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
    ]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
    user32.UnregisterClassW.restype = wintypes.BOOL
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD,
        wintypes.LPCWSTR,
        wintypes.LPCWSTR,
        wintypes.DWORD,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        wintypes.HMENU,
        wintypes.HINSTANCE,
        wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG),
        wintypes.HWND,
        wintypes.UINT,
        wintypes.UINT,
    ]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.TranslateMessage.restype = wintypes.BOOL
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.restype = LRESULT
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
    user32.SetTimer.restype = ctypes.c_size_t
    user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
    user32.KillTimer.restype = wintypes.BOOL
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    user32.LoadIconW.restype = wintypes.HICON
    user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
    user32.CreateIconIndirect.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        wintypes.HMENU,
        wintypes.UINT,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        wintypes.HWND,
        ctypes.c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetCursorPos.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(BITMAPINFOHEADER),
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    gdi32.CreateBitmap.argtypes = [
        ctypes.c_int,
        ctypes.c_int,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.c_void_p,
    ]
    gdi32.CreateBitmap.restype = wintypes.HBITMAP
    gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    gdi32.DeleteObject.restype = wintypes.BOOL
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    def create_dot_icon(rgb: tuple[int, int, int]):
        """Create a 16x16 colored status dot HICON using stdlib Win32 GDI."""
        size = 16
        r, g, b = rgb
        pixels = (ctypes.c_uint32 * (size * size))()
        for y in range(size):
            for x in range(size):
                dx, dy = x - 7.5, y - 7.5
                dist2 = dx * dx + dy * dy
                if dist2 <= 36:
                    pixels[y * size + x] = (0xFF << 24) | (r << 16) | (g << 8) | b
                elif dist2 <= 49:
                    pixels[y * size + x] = 0xFFFFFFFF
                else:
                    pixels[y * size + x] = 0x00000000
        bmi = BITMAPINFOHEADER(
            biSize=ctypes.sizeof(BITMAPINFOHEADER),
            biWidth=size,
            biHeight=-size,
            biPlanes=1,
            biBitCount=32,
            biCompression=0,
        )
        bits_ptr = ctypes.c_void_p()
        hdc = user32.GetDC(None)
        hbm_color = gdi32.CreateDIBSection(
            hdc, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0
        )
        user32.ReleaseDC(None, hdc)
        if not hbm_color or not bits_ptr.value:
            return user32.LoadIconW(None, IDI_APPLICATION), False
        ctypes.memmove(bits_ptr.value, pixels, ctypes.sizeof(pixels))
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, None)
        info = ICONINFO(fIcon=True, hbmMask=hbm_mask, hbmColor=hbm_color)
        hicon = user32.CreateIconIndirect(ctypes.byref(info))
        gdi32.DeleteObject(hbm_color)
        gdi32.DeleteObject(hbm_mask)
        if not hicon:
            return user32.LoadIconW(None, IDI_APPLICATION), False
        return hicon, True

    resolved_cfg = config_path(config_file)
    stop_event = threading.Event()
    state: dict[str, Any] = {
        "last": None,
        "hicon": None,
        "owns_icon": False,
        "menu_map": {},
        "pending_notify": None,
    }

    def fetch_status() -> dict[str, Any]:
        cfg = load_config(resolved_cfg if resolved_cfg.exists() else None, overrides=overrides)
        return tray_state.collect_status(cfg, resolved_cfg)

    def update_tray(hwnd, *, add: bool = False, notify: tuple[str, str] | None = None) -> None:
        curr = state["last"] or fetch_status()
        old_icon, old_owned = state["hicon"], state["owns_icon"]
        new_icon, new_owned = create_dot_icon(status_color(curr))
        state["hicon"], state["owns_icon"] = new_icon, new_owned

        flags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid = NOTIFYICONDATAW(
            cbSize=ctypes.sizeof(NOTIFYICONDATAW),
            hWnd=hwnd,
            uID=1,
            uFlags=flags | (NIF_INFO if notify else 0),
            uCallbackMessage=WM_TRAYICON,
            hIcon=new_icon,
            szTip=tray_state.format_tooltip(curr)[:127],
            szInfo=(notify[1][:255] if notify else ""),
            szInfoTitle=(notify[0][:63] if notify else ""),
            dwInfoFlags=NIIF_INFO if notify else 0,
        )
        shell32.Shell_NotifyIconW(NIM_ADD if add else NIM_MODIFY, ctypes.byref(nid))
        if old_owned and old_icon:
            user32.DestroyIcon(old_icon)

    def show_menu(hwnd) -> None:
        curr = fetch_status()
        state["last"] = curr
        hmenu = user32.CreatePopupMenu()
        menu_map: dict[int, str] = {}
        cmd_id = 1000
        for item in tray_state.menu_items(curr):
            if item.get("separator"):
                user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
                continue
            cmd_id += 1
            flags = MF_STRING
            if not item.get("enabled", True):
                flags |= MF_GRAYED
            if item.get("checked"):
                flags |= MF_CHECKED
            user32.AppendMenuW(hmenu, flags, cmd_id, item["label"])
            menu_map[cmd_id] = item["id"]
        state["menu_map"] = menu_map
        pt = wintypes.POINT()
        user32.GetCursorPos(ctypes.byref(pt))
        user32.SetForegroundWindow(hwnd)
        chosen = user32.TrackPopupMenu(
            hmenu, TPM_RIGHTBUTTON | TPM_RETURNCMD, pt.x, pt.y, 0, hwnd, None
        )
        user32.DestroyMenu(hmenu)
        if chosen and chosen in menu_map:
            action_id = menu_map[chosen]
            if action_id == "quit":
                stop_event.set()
                user32.DestroyWindow(hwnd)
            else:
                try:
                    tray_state.perform_action(action_id, resolved_cfg, overrides=overrides)
                except AKBError:
                    pass
                state["last"] = fetch_status()
                update_tray(hwnd)

    def wnd_proc(hwnd, msg, wparam, lparam):
        if msg == WM_TRAYICON and lparam in {WM_RBUTTONUP, WM_LBUTTONUP, WM_CONTEXTMENU}:
            show_menu(hwnd)
            return 0
        if msg == WM_REFRESH:
            alert = state.get("pending_notify")
            state["pending_notify"] = None
            update_tray(hwnd, notify=alert)
            return 0
        if msg == WM_TIMER:
            if wparam == 2:
                user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_CLOSE:
            user32.DestroyWindow(hwnd)
            return 0
        if msg == WM_COMMAND:
            return 0
        if msg == WM_DESTROY:
            stop_event.set()
            user32.KillTimer(hwnd, 1)
            user32.KillTimer(hwnd, 2)
            nid = NOTIFYICONDATAW(cbSize=ctypes.sizeof(NOTIFYICONDATAW), hWnd=hwnd, uID=1)
            shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            if state["owns_icon"] and state["hicon"]:
                user32.DestroyIcon(state["hicon"])
                state["hicon"] = None
            user32.PostQuitMessage(0)
            return 0
        return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    hinstance = kernel32.GetModuleHandleW(None)
    class_name = f"AKBTrayWindow_{threading.get_ident()}"
    proc_ref = WNDPROC(wnd_proc)
    wc = WNDCLASSW(lpfnWndProc=proc_ref, hInstance=hinstance, lpszClassName=class_name)
    user32.RegisterClassW(ctypes.byref(wc))
    hwnd = user32.CreateWindowExW(
        0, class_name, "AKB Tray", 0, 0, 0, 0, 0, None, None, hinstance, None
    )
    if not hwnd:
        user32.UnregisterClassW(class_name, hinstance)
        raise AKBError("Could not initialize the Windows system tray window.")

    state["last"] = fetch_status()
    update_tray(hwnd, add=True)
    # Periodic 500ms timer wakes GetMessageW so Ctrl+C in a terminal stops cleanly.
    user32.SetTimer(hwnd, 1, 500, None)
    if _auto_quit_ms is not None:
        user32.SetTimer(hwnd, 2, max(10, int(_auto_quit_ms)), None)

    def poll_loop() -> None:
        while not stop_event.wait(max(1, int((state["last"] or {}).get("poll_seconds", 5)))):
            try:
                prev = state["last"]
                curr = fetch_status()
                state["last"] = curr
                alerts = tray_state.detect_notifications(prev, curr)
                if alerts:
                    state["pending_notify"] = alerts[0]
                user32.PostMessageW(hwnd, WM_REFRESH, 0, 0)
            except Exception:
                pass

    threading.Thread(target=poll_loop, daemon=True).start()
    msg = wintypes.MSG()
    try:
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    except KeyboardInterrupt:
        stop_event.set()
        user32.DestroyWindow(hwnd)
    finally:
        stop_event.set()
        user32.UnregisterClassW(class_name, hinstance)
    return 0


def run_tray(
    config_file: Path | None,
    *,
    overrides: dict[str, Any] | None = None,
    backend: str = "auto",
) -> int:
    """Launch the appropriate lightweight tray backend for this operating system."""
    chosen = backend
    if chosen == "auto":
        chosen = "windows" if sys.platform == "win32" else "pystray"
    if chosen == "windows":
        return run_windows_tray(config_file, overrides=overrides)
    return run_pystray(config_file, overrides=overrides)


def tray_command(config: Config, args, overrides: dict[str, Any]) -> int:
    action = getattr(args, "tray_action", None)
    if action == "status":
        output = tray_state.collect_status(config, args.config)
        if args.json:
            emit(output)
        else:
            print(tray_state.format_tooltip(output))
            for item in tray_state.menu_items(output):
                if not item.get("separator"):
                    print(f"  - {item['label']}")
        return 0
    return run_tray(args.config, overrides=overrides, backend=args.backend)


def parser() -> argparse.ArgumentParser:
    cli = argparse.ArgumentParser(
        prog="akb-tray",
        description="Run the optional lightweight AKB system tray / menu bar status utility.",
    )
    cli.add_argument("--config", type=Path, help="UTF-8 TOML configuration")
    cli.add_argument("--workspace", type=Path, help="Override the local processing workspace")
    cli.add_argument(
        "--backend",
        choices=("auto", "windows", "pystray"),
        default="auto",
        help="Tray icon backend",
    )
    cli.add_argument("--status", action="store_true", help="Print headless status and exit")
    cli.add_argument("--json", action="store_true", help="With --status, print JSON")
    return cli


def main(argv: list[str] | None = None) -> int:
    claim_environment()
    args = parser().parse_args(argv)
    overrides: dict[str, Any] = {}
    if args.workspace is not None:
        overrides["paths.workspace"] = args.workspace
    try:
        if args.status:
            cfg = load_config(args.config, overrides=overrides)
            output = tray_state.collect_status(cfg, args.config)
            if args.json:
                emit(output)
            else:
                print(tray_state.format_tooltip(output))
            return 0
        return run_tray(args.config, overrides=overrides, backend=args.backend)
    except AKBError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    except OSError as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

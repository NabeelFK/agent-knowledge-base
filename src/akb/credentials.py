"""Store remote capture bot tokens and the Telegram encryption key in the OS credential store.

There is no file fallback.
"""

import ctypes
import getpass
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import warnings
from pathlib import Path

from akb.errors import RequestError

ENVIRONMENT = "AKB_DISCORD_TOKEN"
SYSTEMD_NAME = "akb-discord-token"
SERVICE = "agent-knowledge-base"
TOKEN = re.compile(r"[A-Za-z0-9._-]{40,256}")
TELEGRAM_TOKEN = re.compile(r"[1-9][0-9]{0,15}:[A-Za-z0-9_-]{30,128}")
MAX_INPUT = 4096
TOOL_SECONDS = 60
NOT_FOUND = 1168
LINUX, MACOS = sys.platform.startswith("linux"), sys.platform == "darwin"
SUPPORTED = os.name == "nt" or LINUX or MACOS

_claimed: str | None = None


class Secret:
    """A value that does not show itself when it is printed, formatted or logged."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret(hidden)"

    def __reduce__(self):
        raise TypeError("A secret cannot be serialized.")


def claim_environment() -> None:
    """Take the token out of the environment, so that no child process inherits it."""
    global _claimed
    _claimed = os.environ.pop(ENVIRONMENT, None)


def parse_token(text: str) -> Secret:
    text = text.strip()
    if not TOKEN.fullmatch(text):
        # The message must not repeat the input, which can be another secret.
        raise RequestError(
            "This is not a Discord bot token. Copy it from the Bot page of your application.",
            "invalid_credential",
        )
    return Secret(text)


def unavailable(message: str) -> RequestError:
    return RequestError(message, "credential_store_unavailable")


def locked(message: str) -> RequestError:
    return RequestError(message, "credential_store_locked")


class WindowsStore:
    """Windows Credential Manager. Entries belong to the current Windows account."""

    def __init__(self) -> None:
        from ctypes import wintypes

        class Credential(ctypes.Structure):
            _fields_ = [
                ("Flags", wintypes.DWORD),
                ("Type", wintypes.DWORD),
                ("TargetName", wintypes.LPWSTR),
                ("Comment", wintypes.LPWSTR),
                ("LastWritten", wintypes.FILETIME),
                ("CredentialBlobSize", wintypes.DWORD),
                ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
                ("Persist", wintypes.DWORD),
                ("AttributeCount", wintypes.DWORD),
                ("Attributes", ctypes.c_void_p),
                ("TargetAlias", wintypes.LPWSTR),
                ("UserName", wintypes.LPWSTR),
            ]

        api = ctypes.WinDLL("advapi32", use_last_error=True)
        pointer = ctypes.POINTER(Credential)
        api.CredWriteW.argtypes = (pointer, wintypes.DWORD)
        api.CredReadW.argtypes = (
            wintypes.LPCWSTR,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(pointer),
        )
        api.CredDeleteW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD)
        api.CredFree.argtypes = (ctypes.c_void_p,)
        api.CredFree.restype = None
        self._api, self._type, self._pointer = api, Credential, pointer

    @staticmethod
    def _failed() -> RequestError:
        return unavailable(
            f"Windows Credential Manager is not available (error {ctypes.get_last_error()}). "
            "Sign in to Windows normally and try again."
        )

    def read(self, account: str) -> str | None:
        found = self._pointer()
        if not self._api.CredReadW(f"{SERVICE}/{account}", 1, 0, ctypes.byref(found)):
            if ctypes.get_last_error() == NOT_FOUND:
                return None
            raise self._failed()
        try:
            size = found.contents.CredentialBlobSize
            return ctypes.string_at(found.contents.CredentialBlob, size).decode("utf-8", "replace")
        finally:
            self._api.CredFree(found)

    def write(self, account: str, value: str) -> None:
        blob = value.encode("utf-8")
        buffer = (ctypes.c_ubyte * len(blob)).from_buffer_copy(blob)
        # Type 1 is a generic credential. Persistence 2 keeps it on this computer after sign-out.
        entry = self._type(
            Type=1,
            TargetName=f"{SERVICE}/{account}",
            CredentialBlobSize=len(blob),
            CredentialBlob=ctypes.cast(buffer, ctypes.POINTER(ctypes.c_ubyte)),
            Persist=2,
            UserName=account,
        )
        if not self._api.CredWriteW(ctypes.byref(entry), 0):
            raise self._failed()

    def delete(self, account: str) -> None:
        if not self._api.CredDeleteW(f"{SERVICE}/{account}", 1, 0):
            if ctypes.get_last_error() != NOT_FOUND:
                raise self._failed()


class SecretServiceStore:
    """Linux Secret Service through `secret-tool`, which belongs to libsecret."""

    def __init__(self) -> None:
        found = shutil.which("secret-tool")
        if found is None or not os.path.isabs(found):
            raise unavailable(
                "No credential store was found. Install secret-tool (package libsecret-tools or "
                "libsecret) and a keyring. Discord also supports explicitly configured headless credentials."
            )
        self._tool = found

    def _run(self, *args: str, account: str, value: str | None = None) -> tuple[int, str, bool]:
        done = failure = None
        try:
            done = subprocess.run(
                [self._tool, *args, "service", SERVICE, "account", account],
                # The secret goes through stdin. Process arguments are visible to other users.
                input=(value or "").encode("utf-8"),
                capture_output=True,
                timeout=TOOL_SECONDS,
            )
        except subprocess.TimeoutExpired:
            failure = locked("The keyring did not answer. Unlock it and try again.")
        except OSError:
            failure = unavailable("secret-tool could not be started.")
        if failure is not None:
            # Raised here, because the original exception can hold output that contains the token.
            raise failure
        return done.returncode, done.stdout.decode("utf-8", "replace"), bool(done.stderr.strip())

    def read(self, account: str) -> str | None:
        code, output, complained = self._run("lookup", account=account)
        if code == 0:
            return output or None
        # A missing entry gives exit code 1 without a message.
        if complained:
            raise unavailable("The keyring is locked or not running. Unlock it and try again.")
        return None

    def write(self, account: str, value: str) -> None:
        code, _, _ = self._run("store", f"--label={label(account)}", account=account, value=value)
        if code or self.read(account) != value:
            raise unavailable("The keyring did not keep the credential. Unlock it and try again.")

    def delete(self, account: str) -> None:
        self._run("clear", account=account)
        if self.read(account) is not None:
            raise unavailable("The keyring did not remove the credential. Unlock it and try again.")


def label(account: str) -> str:
    if account.startswith("telegram-key-"):
        return "AKB Telegram encryption key"
    return "AKB Telegram bot" if account.startswith("telegram-bot-") else "AKB Discord bot"


def system_store():
    require_supported()
    if os.name == "nt":
        return WindowsStore()
    return KeychainStore() if MACOS else SecretServiceStore()


def account(workspace: Path, *, provider: str = "discord") -> str:
    """Name the entry after the workspace, so that two workspaces keep separate tokens."""
    identity = os.path.normcase(str(workspace.resolve()))
    digest = hashlib.sha256(identity.encode("utf-8", "surrogatepass")).hexdigest()[:24]
    return f"{provider}-bot-{digest}"


def systemd_credential() -> str | None:
    folder = os.environ.get("CREDENTIALS_DIRECTORY", "")
    if not LINUX or not os.path.isabs(folder):
        raise unavailable(
            f"systemd did not pass any credentials. Add LoadCredentialEncrypted={SYSTEMD_NAME} "
            "to the service that starts AKB."
        )
    try:
        # O_NONBLOCK keeps a named pipe from stopping AKB before its type is checked.
        fd = os.open(
            os.path.join(folder, SYSTEMD_NAME), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except FileNotFoundError:
        return None
    except OSError:
        raise unavailable("The systemd credential cannot be read.") from None
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise unavailable("The systemd credential is not a regular file.")
        return handle.read(MAX_INPUT + 1).decode("utf-8", "replace")


def frameworks():
    """Load the two macOS system libraries. They need no installation."""
    root = "/System/Library/Frameworks"
    try:
        return (
            ctypes.CDLL(f"{root}/CoreFoundation.framework/CoreFoundation"),
            ctypes.CDLL(f"{root}/Security.framework/Security"),
        )
    except OSError:
        raise unavailable("The macOS Keychain is not available.") from None


def constant(library, name: str) -> int:
    return ctypes.c_void_p.in_dll(library, name).value


def address(library, name: str) -> int:
    return ctypes.addressof(ctypes.c_byte.in_dll(library, name))


class KeychainStore:
    """macOS Keychain through the SecItem functions. `security` would show the token to others."""

    ITEM_NOT_FOUND = -25300
    # Wrong password, no window allowed for the question, and the question was canceled.
    REFUSED = (-25293, -25308, -128)
    UTF8 = 0x08000100

    def __init__(self) -> None:
        core, security = self._core, self._security = frameworks()
        pointer, size = ctypes.c_void_p, ctypes.c_long
        for function, result, arguments in (
            (core.CFRelease, None, (pointer,)),
            (
                core.CFStringCreateWithCString,
                pointer,
                (pointer, ctypes.c_char_p, ctypes.c_uint32),
            ),
            (core.CFDataCreate, pointer, (pointer, ctypes.c_char_p, size)),
            (core.CFDataGetLength, size, (pointer,)),
            (core.CFDataGetBytePtr, pointer, (pointer,)),
            (
                core.CFDictionaryCreate,
                pointer,
                (
                    pointer,
                    ctypes.POINTER(pointer),
                    ctypes.POINTER(pointer),
                    size,
                    pointer,
                    pointer,
                ),
            ),
            (security.SecItemAdd, ctypes.c_int32, (pointer, pointer)),
            (
                security.SecItemCopyMatching,
                ctypes.c_int32,
                (pointer, ctypes.POINTER(pointer)),
            ),
            (security.SecItemUpdate, ctypes.c_int32, (pointer, pointer)),
            (security.SecItemDelete, ctypes.c_int32, (pointer,)),
        ):
            function.restype, function.argtypes = result, arguments

    def _dictionary(self, owned: list, pairs: dict[str, object]) -> int:
        """Build a dictionary. Everything in `owned` is released by the caller."""

        def keep(reference: int | None) -> int:
            if not reference:
                raise unavailable("The macOS Keychain is not available.")
            owned.append(reference)
            return reference

        values = []
        for value in pairs.values():
            if isinstance(value, bytes):
                value = keep(self._core.CFDataCreate(None, value, len(value)))
            elif isinstance(value, str):
                value = keep(
                    self._core.CFStringCreateWithCString(None, value.encode("utf-8"), self.UTF8)
                )
            values.append(value)
        array = ctypes.c_void_p * len(pairs)
        return keep(
            self._core.CFDictionaryCreate(
                None,
                array(*(constant(self._security, name) for name in pairs)),
                array(*values),
                len(pairs),
                address(self._core, "kCFTypeDictionaryKeyCallBacks"),
                address(self._core, "kCFTypeDictionaryValueCallBacks"),
            )
        )

    def _entry(self, account: str) -> dict[str, object]:
        return {
            "kSecClass": constant(self._security, "kSecClassGenericPassword"),
            "kSecAttrService": SERVICE,
            "kSecAttrAccount": account,
        }

    def _call(self, function, *arguments) -> bool:
        """Return False for a missing entry. Every other failure stops the command."""
        status = function(*arguments)
        if status == self.ITEM_NOT_FOUND:
            return False
        if status in self.REFUSED:
            raise locked(
                "The macOS Keychain refused access. Unlock it in a desktop session, allow the "
                "request and try again."
            )
        if status:
            raise unavailable(f"The macOS Keychain is not available (error {status}).")
        return True

    def _release(self, owned: list) -> None:
        for reference in reversed(owned):
            self._core.CFRelease(reference)

    def read(self, account: str) -> str | None:
        owned: list = []
        try:
            query = self._dictionary(
                owned,
                self._entry(account)
                | {
                    "kSecReturnData": constant(self._core, "kCFBooleanTrue"),
                    "kSecMatchLimit": constant(self._security, "kSecMatchLimitOne"),
                },
            )
            found = ctypes.c_void_p()
            search = self._security.SecItemCopyMatching
            if not self._call(search, query, ctypes.byref(found)) or not found.value:
                return None
            owned.append(found.value)
            size = self._core.CFDataGetLength(found.value)
            data = ctypes.string_at(self._core.CFDataGetBytePtr(found.value), size)
            return data.decode("utf-8", "replace")
        finally:
            self._release(owned)

    def write(self, account: str, value: str) -> None:
        owned: list = []
        try:
            secret = {"kSecValueData": value.encode("utf-8")}
            query = self._dictionary(owned, self._entry(account))
            change = self._dictionary(owned, secret)
            if not self._call(self._security.SecItemUpdate, query, change):
                entry = self._entry(account) | {"kSecAttrLabel": label(account)} | secret
                self._call(self._security.SecItemAdd, self._dictionary(owned, entry), None)
        finally:
            self._release(owned)

    def delete(self, account: str) -> None:
        owned: list = []
        try:
            query = self._dictionary(owned, self._entry(account))
            self._call(self._security.SecItemDelete, query)
        finally:
            self._release(owned)


def require_supported() -> None:
    if not SUPPORTED:
        raise RequestError(
            "Remote capture credentials are not supported on this operating system yet.",
            "credential_store_unsupported",
        )


def load(source: str, workspace: Path) -> Secret | None:
    """Read the token from the one source that the owner selected. No other source is tried."""
    require_supported()
    if source == "environment":
        text = _claimed
    elif source == "systemd":
        text = systemd_credential()
    else:
        text = system_store().read(account(workspace))
    return parse_token(text) if text else None


def save(workspace: Path, token: Secret) -> None:
    system_store().write(account(workspace), token.reveal())


def remove(workspace: Path) -> None:
    system_store().delete(account(workspace))


def parse_telegram_token(text: str) -> Secret:
    value = text.strip()
    if not TELEGRAM_TOKEN.fullmatch(value):
        raise RequestError("Enter a Telegram BotFather token.", "invalid_credential")
    return Secret(value)


def prompt_token(from_stdin, parse, prompt):
    if from_stdin:
        text = sys.stdin.read(MAX_INPUT)
        # PowerShell 5.1 can pipe a byte order mark whose spelling depends on the code page.
        return parse(re.sub(r"^[^\x00-\x7f]{1,3}", "", text))
    if sys.stdin.isatty():
        with warnings.catch_warnings():
            warnings.simplefilter("error", getpass.GetPassWarning)
            try:
                return parse(getpass.getpass(prompt))
            except (getpass.GetPassWarning, EOFError):
                pass
    raise RequestError(
        "No terminal can hide the bot token. Use --token-stdin.", "invalid_credential"
    )


def load_telegram(workspace: Path) -> Secret | None:
    text = system_store().read(account(workspace, provider="telegram"))
    return parse_telegram_token(text) if text else None


def save_telegram(workspace: Path, token: Secret) -> None:
    system_store().write(account(workspace, provider="telegram"), token.reveal())


def remove_telegram(workspace: Path) -> None:
    system_store().delete(account(workspace, provider="telegram"))


# The encryption key is named after a random workspace ID stored in the database, never the path,
# so a relocated workspace keeps its key and the bot token stays a separate entry.
WORKSPACE_ID = re.compile(r"[0-9a-f]{32}")
KEY_PREFIX = "akbtk1:"


def key_account(workspace_id: str) -> str:
    if not WORKSPACE_ID.fullmatch(workspace_id):
        raise RequestError("The workspace key identifier is invalid.", "telegram_key_invalid")
    return f"telegram-key-{workspace_id}"


def load_telegram_key(workspace_id: str) -> Secret | None:
    text = system_store().read(key_account(workspace_id))
    if text is None:
        return None
    if not text.startswith(KEY_PREFIX):
        raise RequestError("The stored Telegram encryption key is damaged.", "telegram_key_invalid")
    return Secret(text)


def save_telegram_key(workspace_id: str, key: Secret) -> None:
    system_store().write(key_account(workspace_id), key.reveal())


def remove_telegram_key(workspace_id: str) -> None:
    system_store().delete(key_account(workspace_id))

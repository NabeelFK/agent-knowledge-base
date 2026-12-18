"""Authenticated encryption for held Telegram data.

This is the only module that imports the optional ``cryptography`` package. It uses AES-256-GCM,
HKDF-SHA256 and scrypt from that library, and the standard library's HMAC-SHA256. Callers get a
``RequestError`` with code ``telegram_encryption_unavailable`` when the package is missing, so
Telegram capture fails closed and never stores plaintext.
"""

import base64
import hashlib
import hmac
import json
import os
import struct

from akb.credentials import KEY_PREFIX, WORKSPACE_ID, Secret
from akb.errors import RequestError

VERSION = 1
MAGIC = b"AKBT"
CHUNK = 64 * 1024
TAG = 16
KEY_BYTES = 32
EXPORT_FORMAT = "akb-telegram-key"
# Scrypt parameters for recovery exports: about 64 MiB of memory per derivation (RFC 7914 r=8, p=1).
EXPORT_KDF = {"name": "scrypt", "n": 2**16, "r": 8, "p": 1}
MIN_PASSPHRASE = 12
_HEADER = struct.Struct(">4sBIH")


def _library():
    try:
        from cryptography.exceptions import InvalidTag
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError:
        raise RequestError(
            "Telegram capture needs the optional encryption package. "
            "Install it with: pip install 'agent-knowledge-base[telegram]'",
            "telegram_encryption_unavailable",
        ) from None
    return InvalidTag, hashes, AESGCM, HKDF, Scrypt


def available() -> bool:
    try:
        _library()
    except RequestError:
        return False
    return True


def require() -> None:
    _library()


def new_key() -> Secret:
    _, _, aesgcm, _, _ = _library()
    raw = aesgcm.generate_key(bit_length=256)
    return Secret(KEY_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii"))


def _raw(key: Secret) -> bytes:
    text = key.reveal()
    try:
        raw = base64.urlsafe_b64decode(text.removeprefix(KEY_PREFIX).encode("ascii"))
    except (ValueError, UnicodeError):
        raw = b""
    if not text.startswith(KEY_PREFIX) or len(raw) != KEY_BYTES:
        raise RequestError("The Telegram encryption key is damaged.", "telegram_key_invalid")
    return raw


def _invalid(code="telegram_ciphertext_invalid"):
    return RequestError("Held Telegram data failed authentication.", code)


class Vault:
    """Purpose-separated subkeys derived from one workspace master key."""

    __slots__ = ("_record", "_wrap", "_id", "check", "_aead", "_invalid_tag")

    def __init__(self, key: Secret, workspace_id: str):
        invalid_tag, hashes, aesgcm, hkdf, _ = _library()
        if not WORKSPACE_ID.fullmatch(workspace_id):
            raise RequestError("The workspace key identifier is invalid.", "telegram_key_invalid")
        master, salt = _raw(key), bytes.fromhex(workspace_id)

        def derive(label):
            info = b"akb/telegram/v1/" + label
            return hkdf(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(master)

        self._aead, self._invalid_tag = aesgcm, invalid_tag
        self._record = aesgcm(derive(b"record"))
        self._wrap = aesgcm(derive(b"wrap"))
        self._id = derive(b"id")
        self.check = hmac.new(derive(b"check"), b"akb-key-check", hashlib.sha256).hexdigest()[:32]

    def __repr__(self):
        return "Vault(<keys hidden>)"

    def __reduce__(self):
        raise TypeError("Vault keys cannot be serialized.")

    def identifier(self, kind: str, *parts) -> str:
        """A keyed pseudonym. Equal inputs give equal outputs only with the same key."""
        text = "|".join([kind, *(str(part) for part in parts)])
        return hmac.new(self._id, text.encode("utf-8"), hashlib.sha256).hexdigest()

    def seal(self, value, context: str) -> bytes:
        nonce = os.urandom(12)
        data = json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
        aad = b"akb-tg-v1|record|" + context.encode("utf-8")
        return bytes([VERSION]) + nonce + self._record.encrypt(nonce, data, aad)

    def open(self, blob: bytes, context: str):
        if not isinstance(blob, bytes) or len(blob) < 1 + 12 + TAG or blob[0] != VERSION:
            raise _invalid()
        aad = b"akb-tg-v1|record|" + context.encode("utf-8")
        try:
            data = self._record.decrypt(blob[1:13], blob[13:], aad)
        except self._invalid_tag:
            raise _invalid() from None
        return json.loads(data)

    def writer(self, handle, identity: str) -> "FileWriter":
        return FileWriter(self, handle, identity)

    def read(self, handle, identity: str):
        """Yield authenticated plaintext chunks. Any change, reordering or truncation raises."""
        head = handle.read(_HEADER.size)
        if len(head) != _HEADER.size:
            raise _invalid()
        magic, version, chunk, wrapped_size = _HEADER.unpack(head)
        if magic != MAGIC or version != VERSION or chunk != CHUNK or wrapped_size != 12 + 32 + TAG:
            raise _invalid()
        wrapped = handle.read(wrapped_size)
        if len(wrapped) != wrapped_size:
            raise _invalid()
        header, name = head + wrapped, identity.encode("utf-8")
        try:
            dek = self._wrap.decrypt(wrapped[:12], wrapped[12:], b"akb-tg-v1|dek|" + name)
        except self._invalid_tag:
            raise _invalid() from None
        aead, index, total = self._aead(dek), 0, 0
        block = handle.read(chunk + TAG)
        while True:
            following = handle.read(chunk + TAG) if len(block) == chunk + TAG else b""
            final = not following
            if len(block) <= TAG:
                raise _invalid()
            size = total + len(block) - TAG
            try:
                plain = aead.decrypt(
                    _nonce(index, final), block, _aad(header, name, index, final, size)
                )
            except self._invalid_tag:
                raise _invalid() from None
            total = size
            yield plain
            if final:
                return
            block, index = following, index + 1


def _nonce(index: int, final: bool) -> bytes:
    # Each file has its own random data key, so a counter nonce is never reused with that key.
    return index.to_bytes(11, "big") + (b"\x01" if final else b"\x00")


def _aad(header: bytes, name: bytes, index: int, final: bool, total: int) -> bytes:
    # Binds every chunk to the file header and identity, its position, and for the last chunk,
    # the complete plaintext length.
    tail = struct.pack(">QBQ", index, final, total if final else 0)
    return b"akb-tg-v1|chunk|" + header + b"|" + name + b"|" + tail


class FileWriter:
    """Stream plaintext into the chunked format without holding more than one chunk."""

    def __init__(self, vault: Vault, handle, identity: str):
        dek, nonce = os.urandom(KEY_BYTES), os.urandom(12)
        self._name = identity.encode("utf-8")
        wrapped = nonce + vault._wrap.encrypt(nonce, dek, b"akb-tg-v1|dek|" + self._name)
        self._header = _HEADER.pack(MAGIC, VERSION, CHUNK, len(wrapped)) + wrapped
        self._aead, self._handle = vault._aead(dek), handle
        self._pending, self._index, self.size = bytearray(), 0, 0
        handle.write(self._header)

    def write(self, data: bytes) -> None:
        self._pending += data
        # Keep at least one byte buffered: only finish() knows which chunk is the last.
        while len(self._pending) > CHUNK:
            self._emit(bytes(self._pending[:CHUNK]), False)
            del self._pending[:CHUNK]

    def finish(self) -> None:
        if not self._pending:
            raise RequestError("Submitted file is empty.", "invalid_submission")
        self._emit(bytes(self._pending), True)
        self._pending.clear()

    def _emit(self, chunk: bytes, final: bool) -> None:
        self.size += len(chunk)
        aad = _aad(self._header, self._name, self._index, final, self.size)
        self._handle.write(self._aead.encrypt(_nonce(self._index, final), chunk, aad))
        self._index += 1


def export_key(key: Secret, workspace_id: str, check: str, passphrase: str) -> bytes:
    _, _, aesgcm, _, scrypt = _library()
    if len(passphrase) < MIN_PASSPHRASE:
        raise RequestError(
            f"Use a recovery passphrase of at least {MIN_PASSPHRASE} characters.",
            "telegram_passphrase_weak",
        )
    salt, nonce = os.urandom(16), os.urandom(12)
    kdf = EXPORT_KDF | {"salt": base64.b64encode(salt).decode("ascii")}
    header = {
        "format": EXPORT_FORMAT,
        "version": VERSION,
        "workspace_id": workspace_id,
        "check": check,
        "kdf": kdf,
        "nonce": base64.b64encode(nonce).decode("ascii"),
    }
    wrapping = scrypt(salt=salt, length=32, n=kdf["n"], r=kdf["r"], p=kdf["p"]).derive(
        passphrase.encode("utf-8")
    )
    sealed = aesgcm(wrapping).encrypt(nonce, _raw(key), _canonical(header))
    document = header | {"ciphertext": base64.b64encode(sealed).decode("ascii")}
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("ascii")


def import_key(data: bytes, passphrase: str) -> tuple[Secret, str, str]:
    invalid_tag, _, aesgcm, _, scrypt = _library()
    refused = RequestError(
        "The passphrase is wrong or the recovery export was modified.", "telegram_export_invalid"
    )
    try:
        document = json.loads(data.decode("ascii"))
        header = {key: document[key] for key in document if key != "ciphertext"}
        kdf = header["kdf"]
        valid = (
            header["format"] == EXPORT_FORMAT
            and header["version"] == VERSION
            and WORKSPACE_ID.fullmatch(header["workspace_id"])
            and kdf["name"] == "scrypt"
            and kdf["r"] == 8
            and kdf["p"] == 1
            # Bounds memory: scrypt needs 128 * r * n bytes, at most 128 MiB here.
            and 2**14 <= kdf["n"] <= 2**17
            and kdf["n"] & (kdf["n"] - 1) == 0
        )
        salt = base64.b64decode(kdf["salt"], validate=True)
        nonce = base64.b64decode(header["nonce"], validate=True)
        sealed = base64.b64decode(document["ciphertext"], validate=True)
    except (ValueError, KeyError, TypeError, UnicodeError, AttributeError):
        raise refused from None
    if not valid or len(salt) != 16 or len(nonce) != 12:
        raise refused
    wrapping = scrypt(salt=salt, length=32, n=kdf["n"], r=8, p=1).derive(passphrase.encode("utf-8"))
    try:
        raw = aesgcm(wrapping).decrypt(nonce, sealed, _canonical(header))
    except invalid_tag:
        raise refused from None
    if len(raw) != KEY_BYTES:
        raise refused
    key = Secret(KEY_PREFIX + base64.urlsafe_b64encode(raw).decode("ascii"))
    return key, header["workspace_id"], header["check"]


def _canonical(header) -> bytes:
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode("utf-8")

"""Opt-in paired device storage and one-time pairing codes for Caseback Remote.

Never stores raw device tokens on disk — only per-device random salts and blake2s hashes
under `${XDG_STATE_HOME:-~/.local/state}/caseback/remote-devices.json` (0o700 dir, 0o600 file).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from caseback.agents.io import lock_file
from caseback.ui.text import clean

SCHEMA_VERSION = 1
DEFAULT_DEVICE_TTL = 30 * 86400  # 30 days
PAIR_TTL = 120.0  # 2 minutes
MAX_PAIR_ATTEMPTS = 5
MAX_DEVICES = 32
MAX_LABEL_LEN = 40
# 32 unambiguous Crockford-style characters -> 8 chars = 40 bits of entropy.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_DEVICE_ID = re.compile(r"^[0-9a-f]{8}$")
_HEX_32 = re.compile(r"^[0-9a-f]{32}$")
_HEX_64 = re.compile(r"^[0-9a-f]{64}$")


class DeviceStoreError(Exception):
    """Raised when the paired-device store cannot be safely read or written."""


def store_path() -> Path:
    root = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state")
    if not root.is_absolute():
        root = Path.home() / ".local/state"
    return root / "caseback" / "remote-devices.json"


def _check_safe_path(path: Path) -> None:
    if path.is_symlink() or path.parent.is_symlink():
        raise DeviceStoreError("refusing a linked device store")


def _check_stat(st: os.stat_result) -> None:
    if not stat.S_ISREG(st.st_mode):
        raise DeviceStoreError("device store is not a regular file")
    if hasattr(os, "getuid") and st.st_uid != os.getuid():
        raise DeviceStoreError("device store is not owned by the current user")
    if st.st_mode & 0o077:
        raise DeviceStoreError("device store permissions are too permissive (expected 0600)")


def _clean_label(label: str) -> str:
    flat = " ".join(clean(label).split())
    return flat[:MAX_LABEL_LEN] if flat else "Paired device"


def _digest(secret: str, salt_hex: str) -> str:
    salt = bytes.fromhex(salt_hex)
    return hashlib.blake2s(secret.encode("utf-8"), key=salt, digest_size=32).hexdigest()


@dataclass(frozen=True)
class PairedDevice:
    id: str
    label: str
    salt: str
    token_hash: str
    created_at: float
    last_seen: float
    expires_at: float

    def expired(self, now: float) -> bool:
        return self.expires_at > 0 and now >= self.expires_at

    def to_storage(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "salt": self.salt,
            "hash": self.token_hash,
            "created_at": self.created_at,
            "last_seen": self.last_seen,
            "expires_at": self.expires_at,
        }

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "label": self.label,
            "created_at": self.created_at,
            "last_seen": self.last_seen,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, raw: object) -> PairedDevice | None:
        if not isinstance(raw, dict):
            return None
        dev_id = raw.get("id")
        salt = raw.get("salt")
        token_hash = raw.get("hash")
        label = raw.get("label")
        created_at = raw.get("created_at")
        last_seen = raw.get("last_seen")
        expires_at = raw.get("expires_at")
        if not (
            isinstance(dev_id, str)
            and _DEVICE_ID.fullmatch(dev_id)
            and isinstance(salt, str)
            and _HEX_32.fullmatch(salt)
            and isinstance(token_hash, str)
            and _HEX_64.fullmatch(token_hash)
            and isinstance(label, str)
            and isinstance(created_at, int | float)
            and isinstance(last_seen, int | float)
            and isinstance(expires_at, int | float)
        ):
            return None
        return cls(
            id=dev_id,
            label=_clean_label(label),
            salt=salt,
            token_hash=token_hash,
            created_at=float(created_at),
            last_seen=float(last_seen),
            expires_at=float(expires_at),
        )


def _read_unlocked(path: Path) -> list[PairedDevice]:
    _check_safe_path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DeviceStoreError(f"cannot safely open device store: {exc}") from exc
    try:
        st = os.fstat(fd)
        _check_stat(st)
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            raw = json.loads(fh.read())
    except DeviceStoreError:
        raise
    except (OSError, ValueError):
        return []
    if not isinstance(raw, dict) or raw.get("schema_version") != SCHEMA_VERSION:
        return []
    items = raw.get("devices")
    if not isinstance(items, list):
        return []
    out: list[PairedDevice] = []
    seen: set[str] = set()
    for entry in items:
        dev = PairedDevice.from_dict(entry)
        if dev is not None and dev.id not in seen:
            seen.add(dev.id)
            out.append(dev)
    return out


def _write_unlocked(path: Path, devices: list[PairedDevice]) -> None:
    _check_safe_path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.parent.stat().st_mode & 0o077:
        path.parent.chmod(0o700)
    payload = {
        "schema_version": SCHEMA_VERSION,
        "devices": [d.to_storage() for d in devices],
    }
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            tmp.chmod(0o600)
            out.write(json.dumps(payload, indent=2).encode("utf-8"))
            out.flush()
            os.fsync(out.fileno())
            out.close()
            tmp.replace(path)
        finally:
            tmp.unlink(missing_ok=True)


def list_devices(path: Path | None = None, *, now: float | None = None) -> list[PairedDevice]:
    target = store_path() if path is None else path
    at = time.time() if now is None else now
    return [d for d in _read_unlocked(target) if not d.expired(at)]


def create_device(
    label: str = "",
    *,
    path: Path | None = None,
    ttl: float = DEFAULT_DEVICE_TTL,
    now: float | None = None,
) -> tuple[PairedDevice, str]:
    """Create and persist a paired device, returning `(device, raw_secret)`.

    The raw secret is returned once to set in the HttpOnly cookie and never written to disk.
    """
    target = store_path() if path is None else path
    at = time.time() if now is None else now
    _check_safe_path(target)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with lock_file(target):
        active = [d for d in _read_unlocked(target) if not d.expired(at)]
        existing_ids = {d.id for d in active}
        dev_id = secrets.token_hex(4)
        while dev_id in existing_ids:
            dev_id = secrets.token_hex(4)
        secret = secrets.token_urlsafe(32)
        salt = secrets.token_hex(16)
        device = PairedDevice(
            id=dev_id,
            label=_clean_label(label),
            salt=salt,
            token_hash=_digest(secret, salt),
            created_at=at,
            last_seen=at,
            expires_at=at + max(ttl, 60.0),
        )
        # Keep the newest MAX_DEVICES devices if the list grows large.
        active.append(device)
        _write_unlocked(target, active[-MAX_DEVICES:])
    return device, secret


def revoke_device(device_id: str, *, path: Path | None = None) -> bool:
    """Remove a single paired device by its 8-hex ID. Returns True if removed."""
    if not _DEVICE_ID.fullmatch(device_id):
        return False
    target = store_path() if path is None else path
    _check_safe_path(target)
    if not target.exists():
        return False
    with lock_file(target):
        devices = _read_unlocked(target)
        kept = [d for d in devices if d.id != device_id]
        if len(kept) == len(devices):
            return False
        _write_unlocked(target, kept)
    return True


def revoke_all(*, path: Path | None = None) -> int:
    """Remove all paired devices. Returns the number removed."""
    target = store_path() if path is None else path
    _check_safe_path(target)
    if not target.exists():
        return 0
    with lock_file(target):
        devices = _read_unlocked(target)
        if not devices:
            return 0
        _write_unlocked(target, [])
    return len(devices)


class DeviceVerifier:
    """Live-reloading paired-cookie verifier with throttled last_seen updates."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = store_path() if path is None else path
        self._lock = threading.Lock()
        self._sig: tuple[int, int, int] = (-1, -1, -1)
        self._devices: list[PairedDevice] = []
        self._last_touch: dict[str, float] = {}

    def _reload_if_changed(self) -> list[PairedDevice]:
        try:
            st = self.path.lstat()
        except OSError:
            self._sig = (-1, -1, -1)
            self._devices = []
            return []
        if stat.S_ISLNK(st.st_mode):
            self._sig = (-1, -1, -1)
            self._devices = []
            raise DeviceStoreError("refusing a linked device store")
        sig = (st.st_mtime_ns, st.st_size, st.st_ino)
        if sig != self._sig:
            self._devices = _read_unlocked(self.path)
            self._sig = sig
        return self._devices

    def verify(self, secret: str, *, now: float | None = None) -> PairedDevice | None:
        if not secret or len(secret) > 256:
            return None
        at = time.time() if now is None else now
        matched: PairedDevice | None = None
        should_touch = False
        with self._lock:
            devices = self._reload_if_changed()
            for dev in devices:
                if dev.expired(at):
                    continue
                if secrets.compare_digest(_digest(secret, dev.salt), dev.token_hash):
                    matched = dev
                    last = self._last_touch.get(dev.id, dev.last_seen)
                    if at - last >= 300.0:
                        self._last_touch[dev.id] = at
                        should_touch = True
                    break
        if matched is not None and should_touch:
            self._touch(matched.id, at)
        return matched

    def _touch(self, device_id: str, at: float) -> None:
        try:
            with lock_file(self.path):
                devices = _read_unlocked(self.path)
                updated = [
                    PairedDevice(
                        id=d.id,
                        label=d.label,
                        salt=d.salt,
                        token_hash=d.token_hash,
                        created_at=d.created_at,
                        last_seen=at,
                        expires_at=d.expires_at,
                    )
                    if d.id == device_id
                    else d
                    for d in devices
                    if not d.expired(at)
                ]
                _write_unlocked(self.path, updated)
        except (OSError, DeviceStoreError):
            pass


def _normalize_code(raw: str) -> str:
    return "".join(ch for ch in raw.upper() if ch.isascii() and ch.isalnum())


class PairingSession:
    """Single-use, time-bounded, rate-limited pairing code kept strictly in memory."""

    def __init__(
        self,
        *,
        ttl: float = PAIR_TTL,
        max_attempts: int = MAX_PAIR_ATTEMPTS,
        now: float | None = None,
    ) -> None:
        raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(8))
        self._code = raw
        self.display_code = f"{raw[:4]}-{raw[4:]}"
        at = time.monotonic() if now is None else now
        self._expires = at + max(ttl, 1.0)
        self._max_attempts = max_attempts
        self._attempts = 0
        self._consumed = False
        self._lock = threading.Lock()

    def active(self, *, now: float | None = None) -> bool:
        at = time.monotonic() if now is None else now
        with self._lock:
            return not self._consumed and self._attempts < self._max_attempts and at < self._expires

    def redeem(self, candidate: str, *, now: float | None = None) -> tuple[bool, str]:
        """Attempt to consume the one-time code. Returns `(ok, reason_code)`."""
        at = time.monotonic() if now is None else now
        normalized = _normalize_code(candidate)
        with self._lock:
            if self._consumed:
                return False, "used"
            if self._attempts >= self._max_attempts:
                return False, "locked"
            if at >= self._expires:
                return False, "expired"
            self._attempts += 1
            if secrets.compare_digest(normalized, self._code):
                self._consumed = True
                return True, "ok"
            if self._attempts >= self._max_attempts:
                return False, "locked"
            return False, "invalid"

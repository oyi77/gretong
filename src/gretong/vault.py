"""Encrypted account pool (store/pool.enc + store/key.bin).

Format used by this implementation:

    b"GRT2" + nonce(12) + AES-256-GCM(json([...]), aad=b"gretong-pool-v2")

The original closed-source binary uses a different vault layout.  When an
unrecognised legacy pool is found it is preserved as ``pool.enc.legacy-*``
instead of being silently overwritten.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .paths import ensure_home, store_dir

MAGIC = b"GRT2"
AAD = b"gretong-pool-v2"


class PoolError(RuntimeError):
    pass


@dataclass
class Account:
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    email: str = ""
    password: str = ""
    api_token: str = ""
    account_id: str = ""
    added_at: float = field(default_factory=time.time)
    last_used_at: float | None = None
    uses: int = 0
    state: str = "healthy"  # healthy | parked | burned
    until: float | None = None
    last_error: str | None = None
    source: str = "farm"

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "password": self.password,
            "api_token": self.api_token,
            "account_id": self.account_id,
            "added_at": self.added_at,
            "last_used_at": self.last_used_at,
            "uses": self.uses,
            "state": self.state,
            "until": self.until,
            "last_error": self.last_error,
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Account":
        return cls(
            id=str(raw.get("id") or uuid.uuid4().hex),
            email=str(raw.get("email", "")),
            password=str(raw.get("password", "")),
            api_token=str(raw.get("api_token", "")),
            account_id=str(raw.get("account_id", "")),
            added_at=float(raw.get("added_at") or time.time()),
            last_used_at=(float(raw["last_used_at"]) if raw.get("last_used_at") else None),
            uses=int(raw.get("uses") or 0),
            state=str(raw.get("state") or "healthy"),
            until=(float(raw["until"]) if raw.get("until") else None),
            last_error=(str(raw["last_error"]) if raw.get("last_error") else None),
            source=str(raw.get("source") or "farm"),
        )

    def available(self, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        if self.state == "burned" or not self.api_token or not self.account_id:
            return False
        if self.state == "parked" and self.until and self.until > now:
            return False
        return True


class Vault:
    """Low-level encrypted file store."""

    def __init__(self, directory: Path | None = None) -> None:
        ensure_home()
        self.dir = directory or store_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.path = self.dir / "pool.enc"
        self.key_path = self.dir / "key.bin"

    def _key(self, create: bool = True) -> bytes | None:
        if self.key_path.exists():
            key = self.key_path.read_bytes()
            if len(key) != 32:
                raise PoolError("store/key.bin is not a 32-byte key")
            return key
        if self.path.exists():
            raise PoolError("pool cannot be opened on this machine; the local key file is required")
        if not create:
            return None
        key = os.urandom(32)
        tmp = self.key_path.with_suffix(".tmp")
        tmp.write_bytes(key)
        os.replace(tmp, self.key_path)
        return key

    def exists(self) -> bool:
        return self.path.exists()

    def size(self) -> int:
        return self.path.stat().st_size if self.path.exists() else 0

    def load(self) -> list[Account]:
        if not self.path.exists():
            return []
        raw = self.path.read_bytes()
        if not raw.startswith(MAGIC):
            # Preserve an unknown/legacy vault from another implementation.
            backup = self.path.with_name(f"pool.enc.legacy-{int(time.time())}")
            try:
                os.replace(self.path, backup)
            except OSError:
                pass
            return []
        key = self._key(create=False)
        assert key is not None
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception as exc:  # pragma: no cover
            raise PoolError("cryptography is required to open the pool") from exc
        body = raw[len(MAGIC):]
        if len(body) < 12 + 16:
            raise PoolError("pool is truncated")
        nonce, ciphertext = body[:12], body[12:]
        try:
            plain = AESGCM(key).decrypt(nonce, ciphertext, AAD)
            items = json.loads(plain.decode("utf-8"))
        except Exception as exc:
            raise PoolError("pool could not be decrypted with the local key") from exc
        return [Account.from_dict(x) for x in items if isinstance(x, dict)]

    def save(self, accounts: list[Account]) -> None:
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except Exception as exc:  # pragma: no cover
            raise PoolError("cryptography is required to open the pool") from exc
        key = self._key(create=True)
        assert key is not None
        payload = json.dumps([a.to_dict() for a in accounts], separators=(",", ":")).encode("utf-8")
        nonce = os.urandom(12)
        ciphertext = AESGCM(key).encrypt(nonce, payload, AAD)
        blob = MAGIC + nonce + ciphertext
        fd, tmp = tempfile.mkstemp(prefix=".pool-", dir=str(self.dir))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(blob)
            os.replace(tmp, self.path)
        finally:
            try:
                os.unlink(tmp)
            except OSError:
                pass


class Pool:
    """Thread-safe account pool with least-used selection and cooldowns."""

    def __init__(self, vault: Vault | None = None) -> None:
        self.vault = vault or Vault()
        self._lock = threading.RLock()

    def accounts(self) -> list[Account]:
        with self._lock:
            return self.vault.load()

    def ensure_file(self) -> None:
        with self._lock:
            if not self.vault.exists():
                self.vault.save([])

    def add(self, account: Account) -> Account:
        with self._lock:
            items = self.vault.load()
            items.append(account)
            self.vault.save(items)
            return account

    def update(self, account_id: str, **fields: Any) -> Account | None:
        with self._lock:
            items = self.vault.load()
            found = None
            for acc in items:
                if acc.id == account_id:
                    for k, v in fields.items():
                        if hasattr(acc, k):
                            setattr(acc, k, v)
                    found = acc
                    break
            if found is not None:
                self.vault.save(items)
            return found

    def remove(self, account_id: str) -> bool:
        with self._lock:
            items = self.vault.load()
            kept = [a for a in items if a.id != account_id]
            if len(kept) == len(items):
                return False
            self.vault.save(kept)
            return True

    def acquire(self) -> Account | None:
        now = time.time()
        with self._lock:
            items = self.vault.load()
            usable = [a for a in items if a.available(now)]
            if not usable:
                return None
            usable.sort(key=lambda a: (a.uses, a.last_used_at or 0.0, a.added_at))
            return usable[0]

    def mark_success(self, account_id: str) -> Account | None:
        now = time.time()
        with self._lock:
            items = self.vault.load()
            for acc in items:
                if acc.id == account_id:
                    acc.uses += 1
                    acc.last_used_at = now
                    acc.state = "healthy"
                    acc.until = None
                    acc.last_error = None
                    self.vault.save(items)
                    return acc
        return None

    def park(self, account_id: str, seconds: float, reason: str = "") -> Account | None:
        now = time.time()
        with self._lock:
            items = self.vault.load()
            for acc in items:
                if acc.id == account_id:
                    acc.state = "parked"
                    acc.until = now + seconds
                    acc.last_error = reason[:500] or None
                    self.vault.save(items)
                    return acc
        return None

    def burn(self, account_id: str, reason: str = "") -> Account | None:
        with self._lock:
            items = self.vault.load()
            for acc in items:
                if acc.id == account_id:
                    acc.state = "burned"
                    acc.until = 0.0
                    acc.last_error = reason[:500] or None
                    self.vault.save(items)
                    return acc
        return None

    def stats(self) -> dict[str, int]:
        now = time.time()
        items = self.accounts()
        return {
            "total": len(items),
            "healthy": sum(1 for a in items if a.available(now)),
            "parked": sum(1 for a in items if a.state == "parked" and a.available(now) is False and a.api_token),
            "burned": sum(1 for a in items if a.state == "burned"),
        }

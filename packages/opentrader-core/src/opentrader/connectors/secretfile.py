"""The encrypted secrets file, for a machine with no OS keychain (a VPS, a container).

`opentrader connect`, `opentrader mcp secret`, the Schwab and MCP sign-ins and the UI's
two-factor secret all save through `credentials._keyring()`, which returns the OS keychain
or this file. It is picked when `OPENTRADER_SECRETS=file`, or on its own when no keyring
backend is usable (`OPENTRADER_SECRETS=keyring` keeps the keychain, and its errors, even
then). It answers the same three calls as `keyring` (`get_password`, `set_password`,
`delete_password`), so every connector works through it unchanged.

The file is `$OPENTRADER_HOME/secrets.json` (0600). Everything in it, the names of the saved
entries too, is one Fernet token (AES-128-CBC with an HMAC-SHA256, from `cryptography`), under
a key derived with scrypt from `OPENTRADER_SECRETS_KEY`, or from the file that
`OPENTRADER_SECRETS_KEY_FILE` names (a Docker or systemd secret). The scrypt salt sits beside
the token. Keep the key out of the volume the file is on: with both, the secrets can be read.

Nothing is ever written in the clear: without a key, saving fails and says how to set one. A
wrong key is an error, not an empty file, and a secrets file others could read is refused,
as is a key file anyone on the machine could read (its group may: a secret's 0440).
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import stat
import tempfile
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..core.paths import MODES_APPLY, home
from .credentials import KeychainUnavailableError

SECRETS_ENV = "OPENTRADER_SECRETS"  # file, keyring, or auto (unset)
KEY_ENV = "OPENTRADER_SECRETS_KEY"
KEY_FILE_ENV = "OPENTRADER_SECRETS_KEY_FILE"
MIN_KEY = 16  # characters; `openssl rand -base64 32` gives 44
FORMAT = 1
# scrypt for the file's key: 2**15 rounds, about 32 MiB and a tenth of a second, once a process
SCRYPT = {"n": 2**15, "r": 8, "p": 1}
_derived: dict[tuple[bytes, bytes, int, int, int], bytes] = {}
_lock = threading.Lock()  # one write at a time in this process; flock across processes


class SecretsFileError(KeychainUnavailableError):
    """The secrets file can't be used: no key, a wrong key, or a file others could read."""


def secrets_path() -> Path:
    return home() / "secrets.json"


def read_key(environ: Mapping[str, str] | None = None) -> tuple[str | None, str]:
    """The file's key and where it came from, or None and why there is none."""
    env = os.environ if environ is None else environ
    if env.get(KEY_ENV):
        key, where = env[KEY_ENV].strip(), KEY_ENV
    elif env.get(KEY_FILE_ENV):
        where = env[KEY_FILE_ENV]
        path = Path(where).expanduser()
        try:
            mode = stat.S_IMODE(path.stat().st_mode)
            key = path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            return None, f"{KEY_FILE_ENV} names {where}, which can't be read ({exc.strerror})"
        if (
            MODES_APPLY and mode & 0o007
        ):  # its owner and group (a Docker or systemd secret's) may read it
            return None, (
                f"{KEY_FILE_ENV} names {where}, which anyone on this machine can read "
                f"({mode:04o}); run `chmod 600 {where}` (or 640, or a secret's mode 0440)"
            )
        where = f"{KEY_FILE_ENV} ({where})"
    else:
        return None, f"no key: set {KEY_ENV} or {KEY_FILE_ENV}"
    if len(key) < MIN_KEY:
        return None, f"the key in {where} is too short (at least {MIN_KEY} characters)"
    return key, where


class FileSecrets:
    """keyring's three calls over one encrypted JSON file (see the module's notes)."""

    def __init__(self, path: Path, key: str | None, source: str) -> None:
        self.path = path
        self._key = key
        self.source = source  # where the key came from, or why there is none

    @classmethod
    def from_env(cls, environ: Mapping[str, str] | None = None) -> FileSecrets:
        key, source = read_key(environ)
        return cls(secrets_path(), key, source)

    def describe(self) -> str:
        if self._key is None:
            return f"the encrypted secrets file {self.path} ({self.source})"
        return f"the encrypted secrets file {self.path} (key from {self.source})"

    # -- what keyring does -----------------------------------------------------------------
    def get_password(self, service: str, user: str) -> str | None:
        return self._load().get(service, {}).get(user)

    def set_password(self, service: str, user: str, value: str) -> None:
        with self._writing():
            saved = self._load()
            saved.setdefault(service, {})[user] = value
            self._save(saved)

    def delete_password(self, service: str, user: str) -> None:
        with self._writing():
            saved = self._load()
            if user not in saved.get(service, {}):
                raise LookupError(f"nothing saved for {user}")
            del saved[service][user]
            if not saved[service]:
                del saved[service]
            self._save(saved)

    def ready(self) -> None:
        """Raises SecretsFileError unless entries can be read and saved: a key, and an
        existing file that opens with it and only its owner can read."""
        self._need_key()
        self._load()

    def count(self) -> int:
        return sum(len(users) for users in self._load().values())

    # -- the file ----------------------------------------------------------------------------
    def _need_key(self) -> str:
        if self._key is None:
            raise SecretsFileError(
                f"{self.source}. opentrader saves keys only encrypted, in {self.path}; make a "
                f"key with `openssl rand -base64 32` and keep it outside that folder"
            )
        return self._key

    def _fernet(self, salt: bytes, kdf: Mapping[str, Any]) -> Any:
        from cryptography.fernet import Fernet

        secret = self._need_key().encode()
        n, r, p = int(kdf["n"]), int(kdf["r"]), int(kdf["p"])
        if not (2**14 <= n <= 2**20 and 1 <= r <= 16 and 1 <= p <= 4):
            raise SecretsFileError(f"{self.path} asks for scrypt settings opentrader won't use")
        cache = (hashlib.sha256(secret).digest(), salt, n, r, p)
        if cache not in _derived:
            raw = hashlib.scrypt(secret, salt=salt, n=n, r=r, p=p, maxmem=256 * 2**20, dklen=32)
            _derived[cache] = base64.urlsafe_b64encode(raw)
        return Fernet(_derived[cache])

    def _read(self) -> dict[str, Any] | None:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(self.path, flags)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise SecretsFileError(f"{self.path} can't be opened (a link?): {exc}") from None
        with os.fdopen(fd, encoding="utf-8") as fh:
            info = os.fstat(fh.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise SecretsFileError(f"{self.path} isn't a file")
            if hasattr(os, "getuid") and (info.st_uid != os.getuid() or info.st_mode & 0o077):
                raise SecretsFileError(
                    f"{self.path} could be read by others; run `chmod 600 {self.path}` if it "
                    "is yours"
                )
            try:
                data = json.load(fh)
            except ValueError:
                raise SecretsFileError(f"{self.path} isn't a secrets file") from None
        if not isinstance(data, dict) or data.get("opentrader_secrets") != FORMAT:
            raise SecretsFileError(f"{self.path} isn't a secrets file opentrader can read")
        return data

    def _load(self) -> dict[str, dict[str, str]]:
        from cryptography.fernet import InvalidToken

        data = self._read()
        if data is None:
            return {}
        try:
            salt = base64.b64decode(data["kdf"]["salt"])
            plain = self._fernet(salt, data["kdf"]).decrypt(data["token"].encode())
        except InvalidToken:
            raise SecretsFileError(
                f"{self.path} can't be opened with the key from {self.source}: a wrong key, "
                "or the file was changed"
            ) from None
        except (KeyError, TypeError, ValueError):
            raise SecretsFileError(f"{self.path} is damaged") from None
        saved = json.loads(plain)
        return {s: dict(users) for s, users in saved.items()}

    def _save(self, saved: dict[str, dict[str, str]]) -> None:
        data = self._read()
        kdf = dict(data["kdf"]) if data else {**SCRYPT, "name": "scrypt"}
        if not data:
            kdf["salt"] = base64.b64encode(secrets.token_bytes(16)).decode()
        salt = base64.b64decode(kdf["salt"])
        token = self._fernet(salt, kdf).encrypt(json.dumps(saved, sort_keys=True).encode())
        out = {"opentrader_secrets": FORMAT, "kdf": kdf, "token": token.decode()}
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        fd, tmp = tempfile.mkstemp(prefix=".secrets-", dir=self.path.parent)  # mode 0600
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(out, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
        finally:
            Path(tmp).unlink(missing_ok=True)

    def _writing(self) -> Any:
        """Hold the write lock: this process's, and an flock on secrets.json.lock so two
        processes (the UI and `opentrader connect`) don't lose each other's entry."""
        self._need_key()
        return _FileLock(self.path.with_name(self.path.name + ".lock"))


class _FileLock:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    def __enter__(self) -> _FileLock:
        _lock.acquire()
        try:
            import fcntl
        except ImportError:  # Windows: the process lock only
            return self
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            fcntl.flock(self._fd, fcntl.LOCK_EX)
        except BaseException:
            _lock.release()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        try:
            if self._fd is not None:
                os.close(self._fd)  # closing drops the flock
                self._fd = None
        finally:
            _lock.release()


def choice(environ: Mapping[str, str] | None = None) -> str:
    """`OPENTRADER_SECRETS`: "file", "keyring" or "auto"."""
    env = os.environ if environ is None else environ
    value = env.get(SECRETS_ENV, "").strip().lower()
    return {"keychain": "keyring", "": "auto"}.get(value, value)

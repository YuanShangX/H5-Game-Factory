"""Protect local configuration and task snapshots outside the browser and database trust boundary."""

import os
import stat
import tempfile
from contextlib import suppress
from pathlib import Path

from app.errors import AppError

_DOMAIN = b"h5-game-factory/settings/v1/"
_NO_UI = 1  # CRYPTPROTECT_UI_FORBIDDEN. Never use CRYPTPROTECT_LOCAL_MACHINE.


def _user_cipher(*, create: bool):
    """POSIX only. Publish an owner-only key outside the workspace, never replace a lost key on read."""
    from cryptography.fernet import Fernet

    directory = Path.home() / ".config" / "h5-game-factory"
    if create:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError
    key = directory / "settings.key"
    if create and not key.exists():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
            name = Path(temp.name)
            try:
                temp.write(Fernet.generate_key())
                temp.flush()
                os.fsync(temp.fileno())
                # A different API/worker process may publish the first complete key.
                with suppress(FileExistsError):
                    os.link(name, key)
            finally:
                name.unlink(missing_ok=True)
    with os.fdopen(os.open(key, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as fp:
        info = os.fstat(fp.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError
        return Fernet(fp.read(128))


def protect(data: bytes, purpose: str) -> bytes:
    context = _DOMAIN + purpose.encode("ascii")
    try:
        if os.name == "nt":
            from win32crypt import CryptProtectData

            return CryptProtectData(data, None, context, None, None, _NO_UI)
        return _user_cipher(create=True).encrypt(context + b"\x00" + data)
    except Exception:
        raise AppError(
            503, "vault_write", "无法加密配置，请检查当前系统账户和凭据目录权限"
        ) from None


def unprotect(data: bytes, purpose: str) -> bytes:
    context = _DOMAIN + purpose.encode("ascii")
    try:
        if os.name == "nt":
            from win32crypt import CryptUnprotectData

            return CryptUnprotectData(data, context, None, None, _NO_UI)[1]
        plain = _user_cipher(create=False).decrypt(data)
        prefix = context + b"\x00"
        if not plain.startswith(prefix):
            raise ValueError
        return plain[len(prefix) :]
    except Exception:
        raise AppError(
            503, "vault_read", "无法解密配置，请使用原系统账户并检查配置和密钥备份"
        ) from None

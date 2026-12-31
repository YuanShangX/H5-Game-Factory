"""Confine all paths to a specific subtree, including on case-insensitive Windows volumes."""

import hashlib
import json
import os
import re
import stat
from pathlib import Path
from typing import Any
from uuid import uuid4

from app.errors import AppError

_DEVICE = re.compile(r"^(?:con|prn|aux|nul|conin\$|conout\$|(?:com|lpt)[0-9¹²³])(?:\.|$)", re.I)
_NAME = re.compile(r"[A-Za-z0-9_\u4e00-\u9fff-][A-Za-z0-9_.\u4e00-\u9fff-]{0,127}")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value: Any) -> str:
    return sha(
        json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False
        ).encode()
    )


def checked(root: Path, name: str) -> Path:
    parts = name.split("/")
    if len(name) > 280 or len(parts) > 12:
        raise AppError(422, "invalid_path", "文件路径过长")
    path = root
    for part in parts:
        if (
            not _NAME.fullmatch(part)
            or _DEVICE.match(part)
            or part.endswith(".")
            or part.casefold() in {"node_modules", "credentials", "secrets"}
        ):
            raise AppError(422, "invalid_path", "只允许工程内的规范相对路径")
        path = path / part
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if (
            stat.S_ISLNK(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1)
        ):
            raise AppError(422, "invalid_path", "不允许链接、挂载点或重解析路径")
    if not path.resolve().is_relative_to(root.resolve()):
        raise AppError(422, "invalid_path", "路径不在允许范围内")
    return path


def atomic_write(path: Path, data: bytes, *, replace: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{uuid4().hex}.tmp")
    try:
        with tmp.open("xb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        if replace:
            tmp.replace(path)
        else:
            # Hard-link creation is exclusive on both NTFS and POSIX. Immediately unlink the temp.
            os.link(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def file_digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def manifest(root: Path) -> dict[str, str]:
    result = {}
    for path in sorted(root.rglob("*")):
        name = path.relative_to(root).as_posix()
        checked(root, name)
        if path.is_file():
            result[name] = file_digest(path)
    return result

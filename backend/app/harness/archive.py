"""Closed release format. Never delegate path handling to an archive extractor."""

import io
import re
import stat
import zipfile
import zlib
from pathlib import Path

from app.errors import AppError
from app.harness.files import checked, manifest, sha

MAX_SITE = 100_000_000
MAX_ZIP = MAX_SITE + 1_000_000
CORE = frozenset({"index.html", "game.js", "game.css"})
LICENSE = "three-license.txt"
ASSET = re.compile(r"assets/[a-z][a-z0-9_-]{0,39}\.(?:png|wav)")


class ArchiveError(AppError):
    def __init__(self, message: str):
        super().__init__(409, "archive_invalid", message)


def validate_names(hashes: dict[str, str]):
    if not hashes.keys() >= CORE or len(hashes) > 28:
        raise ArchiveError("入口、脚本或样式缺失，或文件数量超过上限")
    for name in hashes:
        if name not in CORE and name != LICENSE and not ASSET.fullmatch(name):
            raise ArchiveError("构建清单包含未批准的文件")


def pack(folder: Path, hashes: dict[str, str]) -> bytes:
    validate_names(hashes)
    output = io.BytesIO()
    total = 0
    with zipfile.ZipFile(output, "w", allowZip64=False) as archive:
        for name, digest in sorted(hashes.items()):
            path = checked(folder, name)
            total += path.stat().st_size
            if total > MAX_SITE:
                raise ArchiveError("静态站点总大小超过上限")
            data = path.read_bytes()
            if sha(data) != digest:
                raise ArchiveError("打包期间源文件已变更")
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = (stat.S_IFREG | 0o644) << 16
            archive.writestr(entry, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    return output.getvalue()


def read_archive(path: Path, digest: str) -> bytes:
    try:
        if path.stat().st_size <= MAX_ZIP:
            data = path.read_bytes()
            if sha(data) == digest:
                return data
    except OSError:
        pass
    raise ArchiveError("ZIP 原件缺失、过大或与登记的 SHA-256 不一致")


def unpack(data: bytes, destination: Path, hashes: dict[str, str]) -> list[str]:
    """Only allow known files with their original bytes. Missing files can be diagnosed offline."""
    validate_names(hashes)
    if len(data) > MAX_ZIP or not data.startswith(b"PK\x03\x04"):
        raise ArchiveError("ZIP 格式或大小无效")
    destination.mkdir(parents=True, exist_ok=False)
    try:
        with zipfile.ZipFile(io.BytesIO(data), "r") as archive:
            entries = archive.infolist()
            if (
                archive.comment
                or len(entries) > len(hashes)
                or sum(i.file_size for i in entries) > MAX_SITE
            ):
                raise ArchiveError("ZIP 有额外内容或解压体积超出限制")
            seen = set()
            for item in entries:
                name = item.filename
                mode = stat.S_IFMT(item.external_attr >> 16)
                if (
                    name not in hashes
                    or name in seen
                    or item.orig_filename != name
                    or item.extra
                    or item.comment
                    or item.flag_bits & 1
                    or mode not in (0, stat.S_IFREG)
                    or item.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED)
                ):
                    raise ArchiveError("ZIP 存在重复、越界、加密或未批准的文件")
                seen.add(name)
                path = checked(destination, name)
                with archive.open(item) as src:
                    content = src.read(item.file_size + 1)
                if len(content) != item.file_size or sha(content) != hashes[name]:
                    raise ArchiveError("解压文件与已通过试玩的源文件不一致")
                path.parent.mkdir(parents=True, exist_ok=True)
                with path.open("xb") as f:
                    f.write(content)
    except (
        zipfile.BadZipFile,
        zipfile.LargeZipFile,
        zlib.error,
        EOFError,
        UnicodeError,
        NotImplementedError,
    ) as exc:
        raise ArchiveError("ZIP 损坏或无法按规定格式解压") from exc
    if manifest(destination) != {key: hashes[key] for key in seen}:
        raise ArchiveError("解压后的目录摘要不一致")
    return sorted(hashes.keys() - seen)

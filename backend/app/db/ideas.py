"""Validated, all-or-nothing import of ideas and their original source records."""

import csv
import hashlib
import io
import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from .models import Idea, IdeaSource


@dataclass(frozen=True)
class SourceRow:
    source_no: str
    raw_description: str
    prior_uses: int


@dataclass(frozen=True)
class ImportResult:
    source_key: str
    sources: int
    ideas: int
    new_sources: int
    new_ideas: int


def _normalize(raw: str) -> str:
    return raw.replace("\r\n", "\n").replace("\r", "\n").strip()


def _decode(data: bytes) -> tuple[str, str]:
    for encoding in ("utf-8-sig" if data.startswith(b"\xef\xbb\xbf") else "utf-8", "gbk"):
        try:
            return data.decode(encoding), encoding
        except UnicodeDecodeError:
            continue
    raise ValueError("文件编码应为 UTF-8、UTF-8 BOM 或 GBK")


def _parse(records: Iterable[Mapping]) -> list[SourceRow]:
    rows = []
    seen = set()
    for index, record in enumerate(records, 1):
        if not isinstance(record, Mapping):
            raise ValueError(f"第 {index} 条应为对象")
        number = record.get("序号", record.get("source_no"))
        if type(number) not in (str, int) or not (no := str(number).strip()) or "\x00" in no:
            raise ValueError(f"第 {index} 条缺少有效的序号")
        if no in seen:
            raise ValueError(f"序号 {no} 重复")
        seen.add(no)
        if None in record:
            raise ValueError(f"序号 {no} 出现多余的 CSV 列")
        raw = record.get("创意描述", record.get("description"))
        if not isinstance(raw, str) or not _normalize(raw) or "\x00" in raw:
            raise ValueError(f"序号 {no} 的创意描述为空或无效")
        count = str(record.get("调用次数", record.get("prior_uses", 0))).strip()
        if not re.fullmatch(r"[0-9]+", count) or len(count) > 10 or int(count) > 2147483647:
            raise ValueError(f"序号 {no} 的调用次数应为非负整数且不超过 2147483647")
        rows.append(SourceRow(no, raw, int(count)))
    if not rows:
        raise ValueError("没有可导入的创意")
    return rows


def import_file(session: Session, path: Path) -> ImportResult:
    return import_data(session, path.name, path.read_bytes())


def import_data(session: Session, filename: str, data: bytes) -> ImportResult:
    path = Path(filename)
    text, encoding = _decode(data)
    kind = path.suffix.lower().lstrip(".")
    if kind == "csv":
        reader = csv.DictReader(io.StringIO(text, newline=""), strict=True)
        try:
            fields = reader.fieldnames or []
            if len(set(fields)) != len(fields) or not {"序号", "创意描述", "调用次数"} <= set(
                fields
            ):
                raise ValueError("CSV 需要不重复的表头，并包含序号、创意描述、调用次数")
            rows = _parse(reader)
        except csv.Error as exc:
            raise ValueError(f"CSV 第 {reader.line_num} 行格式错误") from exc
    elif kind == "json":
        records = json.loads(text)
        if not isinstance(records, list):
            raise ValueError("JSON 顶层需要是数组")
        rows = _parse(records)
    else:
        raise ValueError("仅支持 CSV、JSON")
    return _persist(
        session,
        rows,
        kind=kind,
        key=f"{kind}:{hashlib.sha256(data).hexdigest()}",
        origin={"filename": path.name, "encoding": encoding},
    )


def import_descriptions(
    session: Session, descriptions: list[str], *, kind: str, request_id: str, origin: dict
) -> ImportResult:
    if kind not in {"manual", "ai"}:
        raise ValueError("创意录入来源无效")
    rows = _parse(
        {"source_no": idx, "description": desc} for idx, desc in enumerate(descriptions, 1)
    )
    return _persist(session, rows, kind=kind, key=f"{kind}:{request_id}", origin=origin)


def _persist(
    session: Session, rows: list[SourceRow], *, kind: str, key: str, origin: dict[str, str]
) -> ImportResult:
    # Insert in a stable order so concurrent imports take unique-index locks consistently.
    descriptions: dict[str, str] = {}
    fingerprints: dict[str, str] = {}
    for row in rows:
        description = _normalize(row.raw_description)
        digest = hashlib.sha256(description.encode("utf-8")).hexdigest()
        if descriptions.setdefault(digest, description) != description:
            raise ValueError(f"序号 {row.source_no} 的摘要与另一条创意冲突")
        fingerprints[row.source_no] = digest

    new_ideas = 0
    idea_ids = {}
    keys = sorted(descriptions)
    for start in range(0, len(keys), 500):
        chunk = keys[start : start + 500]
        values = [
            {
                "fingerprint": digest,
                "description": descriptions[digest],
                "title": descriptions[digest].splitlines()[0],
            }
            for digest in chunk
        ]
        stmt = insert(Idea).on_conflict_do_nothing(index_elements=[Idea.fingerprint])
        new_ideas += len(session.scalars(stmt.returning(Idea.id), values).all())
        existing = session.execute(
            select(Idea.id, Idea.fingerprint, Idea.description).where(Idea.fingerprint.in_(chunk))
        )
        for idea_id, fingerprint, content in existing:
            if content != descriptions[fingerprint]:
                raise ValueError(f"数据库中存在摘要相同但正文不同的创意 {idea_id}")
            idea_ids[fingerprint] = idea_id

    sources = [
        {
            "source_key": key,
            "source_no": row.source_no,
            "source_kind": kind,
            "origin": origin,
            "raw_description": row.raw_description,
            "prior_uses": row.prior_uses,
            "idea_id": idea_ids[fingerprints[row.source_no]],
        }
        for row in rows
    ]
    stmt_sources = insert(IdeaSource).on_conflict_do_nothing(
        index_elements=[IdeaSource.source_key, IdeaSource.source_no]
    )
    new_sources = len(session.scalars(stmt_sources.returning(IdeaSource.source_no), sources).all())
    return ImportResult(key, len(rows), len(descriptions), new_sources, new_ideas)

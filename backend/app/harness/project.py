"""Per-game Git storage with detached, single-run worktrees. No shell is exposed to a model."""

import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from app.errors import AppError
from app.harness.files import atomic_write, checked, sha

COMMIT = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
SOURCE_TYPES = {".ts", ".tsx", ".js", ".css", ".json", ".glsl", ".vert", ".frag"}


def _git(cwd: Path, *args: str) -> str:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "COMSPEC"}
    }
    env.update(
        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C"
    )
    command = [
        "git",
        "-c",
        "core.hooksPath=" + os.devnull,
        "-c",
        "core.autocrlf=false",
        "-c",
        "core.longpaths=true",
        "-c",
        "user.name=H5 Factory",
        "-c",
        "user.email=factory@localhost",
        "-c",
        "commit.gpgsign=false",
        *args,
    ]
    try:
        run = subprocess.run(
            command,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=45,
            check=True,
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise AppError(
            503, "git_error", "Git 操作失败，请检查本机 Git 和工程版本", details={"action": args[0]}
        ) from error
    return run.stdout.decode("utf8", errors="replace")


@dataclass(frozen=True)
class Project:
    directory: Path
    work: Path
    limit: int

    @classmethod
    def create(
        cls, root: Path, game: UUID, task: UUID, run: UUID, base: str | None, limit: int = 2_000_000
    ):
        directory = checked(root, f"games/{game}")
        repo = checked(directory, "repo")
        work = checked(directory, f"work/{task}/{run}")
        if base and not COMMIT.fullmatch(base):
            raise AppError(422, "invalid_commit", "基线提交编号无效")
        if work.exists():
            raise AppError(409, "run_exists", "执行副本已存在，不能覆盖旧执行")
        if not (repo / ".git").is_dir():
            if base:
                raise AppError(409, "missing_repo", "历史源码仓库不可用")
            repo.mkdir(parents=True, exist_ok=True)
            _git(repo, "init", "--quiet", "--initial-branch=main")
            _git(repo, "commit", "--allow-empty", "-m", "Initialize game")
        work.parent.mkdir(parents=True, exist_ok=True)
        _git(repo, "worktree", "add", "--detach", "--quiet", str(work), base or "main")
        return cls(directory, work, limit)

    def _source(self, name: str) -> Path:
        path = checked(self.work, name)
        if not name.startswith("src/") or path.suffix not in SOURCE_TYPES:
            raise AppError(403, "source_permission", "只允许访问 src 下的游戏源码")
        return path

    def files(self) -> list[str]:
        root = checked(self.work, "src")
        names = []
        for entry in sorted(root.rglob("*")):
            name = entry.relative_to(self.work).as_posix()
            if checked(self.work, name).is_file():
                self._source(name)
                names.append(name)
        return names

    def read(self, name: str) -> str:
        path = self._source(name)
        if not path.is_file():
            raise AppError(404, "missing_source", "找不到此源码文件")
        if path.stat().st_size > self.limit:
            raise AppError(413, "source_limit", "源码文件超过限制")
        return path.read_bytes().decode("utf-8")

    def validate_write(self, name: str, content: str) -> Path:
        target = self._source(name)
        data = content.encode()
        existing = self.files()
        siblings = [p for p in existing if p != name]
        if (
            len(siblings) >= 128
            or len(data) + sum((self.work / p).stat().st_size for p in siblings) > self.limit
        ):
            raise AppError(413, "source_limit", "工程源码超出文件数或容量限制")
        if "\x00" in content or name.casefold() in {p.casefold() for p in siblings}:
            raise AppError(422, "source_conflict", "源码包含空字节或文件名大小写冲突")
        if target.is_dir():
            raise AppError(422, "source_conflict", "目标文件与已有目录冲突")
        return target

    def write(self, name: str, content: str) -> dict:
        target = self.validate_write(name, content)
        data = content.encode()
        before = target.read_bytes() if target.is_file() else None
        atomic_write(target, data, replace=True)
        return {"path": name, "sha256": sha(data), "size": len(data), "changed": before != data}

    def diff(self) -> str:
        if not self.files():
            return ""
        _git(self.work, "add", "--", "src")
        return _git(self.work, "diff", "--cached", "--no-ext-diff", "--no-textconv", "--", "src")

    def commit(self) -> str:
        if not self.files():
            raise AppError(409, "empty_project", "没有可以提交的游戏源码")
        if self.diff():
            _git(self.work, "commit", "-m", "Game source " + self.work.name)
        commit = _git(self.work, "rev-parse", "HEAD").strip()
        _git(self.work, "update-ref", f"refs/factory/runs/{self.work.name}", commit)
        return commit


def compare(root: Path, game: UUID, before: str, after: str) -> str:
    if not COMMIT.fullmatch(before) or not COMMIT.fullmatch(after):
        raise AppError(422, "invalid_commit", "版本对应的提交编号无效")
    return _git(
        checked(root, f"games/{game}/repo"),
        "diff",
        "--no-ext-diff",
        "--no-textconv",
        before,
        after,
        "--",
        "src",
    )

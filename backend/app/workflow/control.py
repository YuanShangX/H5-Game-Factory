"""Local worker control. A drain targets only the current heartbeat generation."""

import json
import re
import time
from pathlib import Path

from app.config import Settings
from app.errors import AppError
from app.harness.files import atomic_write, checked

MAX_AGE = 15


def live_pools(settings: Settings) -> dict[Path, dict]:
    root = checked(settings.data_root, "workers")
    pools = {}
    for file in root.glob("*.json"):
        if not re.fullmatch(r"[a-f0-9]{12}", file.stem):
            continue
        try:
            file = checked(root, file.name)
            stat = file.stat()
            if time.time() - stat.st_mtime > MAX_AGE or stat.st_size > 1024:
                continue
            data = json.loads(file.read_bytes())
            size = data["capacity"]
            if type(size) is int and 0 <= size <= 12:
                pools[file] = data
        except (OSError, AppError, ValueError, KeyError, TypeError):
            continue
    return pools


def request_drain(settings: Settings) -> list[Path]:
    pools = live_pools(settings)
    if any(state.get("drainable") is not True for state in pools.values()):
        raise AppError(409, "legacy_worker", "有旧版 Worker 不支持平稳停机，未发送停机请求。")
    for heartbeat in pools:
        marker = checked(heartbeat.parent, heartbeat.stem + ".drain")
        atomic_write(marker, b"drain", replace=True)
        # A concurrent drain may have completed since the directory scan.
        if not heartbeat.exists():
            marker.unlink(missing_ok=True)
    return list(pools)


def wait_stopped(pools: list[Path], timeout: float) -> None:
    deadline = time.monotonic() + timeout
    pending = set(pools)
    while pending:
        for heartbeat in tuple(pending):
            try:
                modified = heartbeat.stat().st_mtime
            except FileNotFoundError:
                pending.remove(heartbeat)
                continue
            if time.time() - modified > MAX_AGE:
                raise AppError(
                    503, "worker_stale", "Worker 心跳已中断，无法确认在途步骤和回执是否处理完毕。"
                )
        if not pending:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise AppError(
                409,
                "drain_pending",
                "仍在等待 Worker 处理已领取的步骤和回执。请求继续生效，可再次运行此命令查看。",
            )
        time.sleep(min(0.25, remaining))

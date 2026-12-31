"""Run only the factory-owned compiler with a whitelisted virtual project on stdin."""

import asyncio
import html
import json
import os
import shutil

from app.db.connection import BACKEND
from app.errors import AppError
from app.harness.project import Project

RUNTIME = BACKEND.parent / "runtime"
STYLE = """*{box-sizing:border-box}html,body,#app{margin:0;width:100%;height:100%;overflow:hidden}body{font-family:system-ui,sans-serif;overscroll-behavior:none;touch-action:none;-webkit-user-select:none;user-select:none}canvas{display:block;touch-action:none}button{font:inherit;touch-action:manipulation;cursor:pointer}button:focus-visible{outline:3px solid #6495ed}"""


def entry(title: str) -> str:
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover"><title>{html.escape(title)}</title>
<link rel="icon" href="data:,"><link rel="stylesheet" href="./game.css"><script defer src="./game.js"></script></head>
<body><main id="app"></main></body></html>"""


def _sources(project: Project) -> dict[str, str]:
    return {name: project.read(name) for name in project.files()}


async def compile_game(project: Project, engine: str, title: str) -> dict:
    sources = await asyncio.to_thread(_sources, project)
    if not sources.get("src/main.ts", "").strip():
        return {"ok": False, "errors": [{"text": "缺少入口 src/main.ts"}]}
    node = shutil.which("node")
    if not node or not (RUNTIME / "node_modules/esbuild").is_dir():
        raise AppError(
            503, "compiler_missing", "缺少 Node 或 esbuild，请在 runtime 目录安装锁定依赖"
        )
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"SYSTEMROOT", "PATH", "WINDIR", "TEMP", "TMP", "PATHEXT"}
    }
    request = json.dumps({"files": sources, "engine": engine}, ensure_ascii=False).encode()
    process = await asyncio.create_subprocess_exec(
        node,
        "--max-old-space-size=256",
        str(RUNTIME / "build.mjs"),
        cwd=RUNTIME,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        creationflags=0x08000000 if os.name == "nt" else 0,
    )
    try:
        async with asyncio.timeout(50):
            output, _ = await process.communicate(request)
    except TimeoutError:
        raise AppError(504, "compiler_timeout", "游戏编译超时") from None
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode or not output or len(output) > 12_000_000:
        raise AppError(503, "compiler_error", "编译器运行失败，请核对 runtime 依赖和游戏体积")
    result = json.loads(output)
    if result["ok"]:
        files = result["files"]
        if not files.get("game.js") or set(files) - {"game.js", "game.css"}:
            raise AppError(409, "compiler_output", "编译结果缺少游戏入口或存在未声明文件")
        files["game.css"] = STYLE + "\n" + files.get("game.css", "")
        files["index.html"] = entry(title)
        if engine == "three":
            files["three-license.txt"] = (RUNTIME / "node_modules/three/LICENSE").read_text(
                encoding="utf-8"
            )
    return result

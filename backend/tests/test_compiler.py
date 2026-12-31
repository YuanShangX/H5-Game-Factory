"""Run the installed esbuild and Chromium. Use only test sources and temporary directories."""

import asyncio
from uuid import uuid4

import httpx
import pytest

from app.harness.browser import startup
from app.harness.compiler import compile_game
from app.harness.files import fingerprint, manifest
from app.harness.preview import isolated_site
from app.harness.project import Project
from app.production.spec import DEVICES


def test_compile_and_boot_isolated_site(tmp_path):
    p = Project.create(tmp_path, uuid4(), uuid4(), uuid4(), None)
    p.write("src/main.ts", """import './game.css';import {mount} from './scene';mount()""")
    p.write(
        "src/scene.ts",
        """export function mount():void{ document.getElementById('app')!.innerHTML='<canvas id="game"></canvas>'; }""",
    )
    p.write("src/game.css", "#game{background:teal}")
    result = asyncio.run(compile_game(p, "canvas2d", "testing <script>"))
    assert result["ok"], result
    target = tmp_path / "site"
    target.mkdir()
    for k, v in result["files"].items():
        (target / k).write_bytes(v.encode())
    digest = fingerprint(manifest(target))
    checked = asyncio.run(startup(target, digest, DEVICES[0]))
    assert checked["ok"], checked
    with isolated_site(target, digest) as url, httpx.Client(trust_env=False) as client:
        response = client.get(url)
        assert response.status_code == 200 and "&lt;script&gt;" in response.text
        prefix = url.rsplit("/", 1)[0]
        assert client.get(prefix + "/api/overview").status_code == 404
        assert client.get(url, headers={"Host": "outside.invalid"}).status_code == 403
        (target / "game.js").write_bytes(b"changed")
        assert client.get(prefix + "/game.js").status_code == 409


@pytest.mark.parametrize(
    "src",
    [
        "import x from '../../other';alert(x)",
        "import 'fs'",
        "const v: =",
        "import '../.env'",
        "import 'three'",
    ],
)
def test_closed_virtual_project(tmp_path, src):
    p = Project.create(tmp_path, uuid4(), uuid4(), uuid4(), None)
    p.write("src/main.ts", src)
    reply = asyncio.run(compile_game(p, "canvas2d", "closed"))
    assert not reply["ok"] and reply["errors"]

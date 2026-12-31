"""Opt-in check of real downloads on a plain static HTTP server without the studio."""

import asyncio
import json
import os
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from app.config import get_settings
from app.db.connection import BACKEND, build_engine, session_factory
from app.harness.archive import unpack
from app.harness.browser import browser_session, play_page
from app.harness.files import atomic_write, manifest, sha
from app.harness.replay import Driver
from app.production.spec import CORE, Device
from tests.replay_delivery import open_delivery, read_downloads
from tests.verify_acceptance import verify_interaction


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@contextmanager
def static_site(directory):
    handler = partial(QuietHandler, directory=directory)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.1,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join(timeout=5)


async def play(browser, url, device, plan, folder):
    async with play_page(browser, url, device) as obs:
        page = obs.page
        await page.goto(url, wait_until="load", timeout=18000)
        await page.locator("canvas#game").wait_for(state="visible")
        await page.wait_for_timeout(250)
        driver = await Driver.create(page, device.touch)
        results = {}
        frames = {}
        accepted = dict(plan.cases())
        for scene in plan.scenarios[: len(CORE)]:
            results[scene.key] = await driver.play(scene)
            if scene.key in {"play", "finish"}:
                picture = await page.screenshot(type="jpeg", quality=90)
                name = f"{device.name}-{scene.key}.jpg"
                atomic_write(folder / name, picture, replace=True)
                frames[name] = sha(picture)
        fits = await page.evaluate(
            """()=>document.documentElement.scrollWidth<=innerWidth+1 &&
                  document.documentElement.scrollHeight<=innerHeight+1"""
        )
        record = {
            "device": device.model_dump(),
            "browser": browser.version,
            "loaded": sorted(obs.loaded),
            "failures": obs.failures,
            "blocked": obs.blocked,
            "fits": fits,
            "cases": results,
            "frames": frames,
        }
        atomic_write(
            folder / f"{device.name}.json",
            json.dumps(record, ensure_ascii=False, indent=2).encode(),
            replace=True,
        )
        assert fits and not obs.failures and not obs.blocked, record
        assert tuple(results) == CORE
        for key, result in results.items():
            verify_interaction(key, {**accepted[key], "device": device.model_dump()}, result)


async def replay(site, plan, folder):
    with static_site(site) as url:
        async with browser_session() as browser:
            for device in (
                Device(name="touch", width=412, height=915, touch=True),
                Device(name="mouse", width=1366, height=768, touch=False),
            ):
                await play(browser, url, device, plan, folder)


@pytest.mark.skipif(not os.getenv("H5_AUDIT_DELIVERY"), reason="requires downloaded releases")
def test_standalone_site(tmp_path):
    settings = get_settings()
    index = read_downloads(Path(os.environ["H5_AUDIT_DELIVERY"]))
    directory = Path(os.environ.get("H5_DELIVERY_DIR", BACKEND.parent / "交付")).resolve()
    screenshots = Path(os.environ.get("H5_SCREENSHOTS", tmp_path)) / "static-http"
    engine = build_engine(settings.sqlalchemy_url).execution_options(postgresql_readonly=True)
    sessions = session_factory(engine)
    try:
        for item in index:
            source, product, plan = open_delivery(sessions, settings, directory, item)
            key = product.build.id
            site = tmp_path / str(key)
            assert not unpack(product.raw, site, product.files)
            asyncio.run(replay(site, plan, screenshots / str(key)))
            assert manifest(site) == product.files
            source.check()
            print(item["filename"], item["sha256"], flush=True)
    finally:
        engine.dispose()

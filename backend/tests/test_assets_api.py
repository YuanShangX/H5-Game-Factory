import base64

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import expect, sync_playwright

from app.config import Settings
from app.db.connection import BACKEND
from app.main import create_app
from tests.test_live_model import solid
from tests.test_studio import serve


def test_upload_requires_terms_and_checks_content(engine, tmp_path):
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with TestClient(app) as client:
        payload = dict(
            source="许可图片",
            terms="限测试",
            permitted=True,
            content=base64.b64encode(solid(1)).decode(),
        )
        for change in [{"terms": " "}, {"permitted": False}, {"content": "bad"}]:
            assert client.post("/api/assets", json={**payload, **change}).status_code == 422
        saved = client.post("/api/assets", json=payload)
        assert saved.status_code == 200, saved.text
        assert client.post("/api/assets", json=payload).json() == saved.json()
        key = saved.json()["id"]
        listing = client.get("/api/assets?q=许可")
        assert listing.status_code == 200, listing.text
        assert [a["id"] for a in listing.json()["items"]] == [key]
        assert client.get(f"/api/assets/{key}/file").content.startswith(b"\x89PNG")
        (tmp_path / "assets" / saved.json()["digest"] / "original.png").unlink()
        assert client.get(f"/api/assets/{key}/file").status_code == 409


@pytest.mark.skipif(
    not (BACKEND.parent / "frontend/dist/index.html").exists(), reason="build frontend first"
)
def test_upload_asset_in_browser(engine, tmp_path):
    app = create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    with serve(app) as url, sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.set_default_timeout(8000)
        page.goto(url + "/#/assets")
        page.get_by_role("button", name="导入素材").click()
        page.get_by_label("选择素材文件").set_input_files(
            {"name": "tile.png", "mimeType": "image/png", "buffer": solid(0)}
        )
        page.get_by_label("素材来源").fill("红色地块")
        page.get_by_label("使用条件").fill("测试用途")
        page.get_by_role("checkbox").check()
        page.get_by_role("button", name="保存素材").click()
        expect(page.get_by_text("红色地块", exact=True)).to_be_visible()
        page.locator(".media-grid summary").click()
        expect(page.get_by_text("测试用途")).to_be_visible()
        assert page.locator(".media-frame img").evaluate("img=>img.naturalWidth") == 96
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
        browser.close()

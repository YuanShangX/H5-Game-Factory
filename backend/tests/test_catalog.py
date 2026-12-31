import asyncio
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.ai.gateway import Gateway
from app.catalog import Generate, generate
from app.config import Settings, get_settings
from app.db.__main__ import DEFAULT_CATALOG
from app.db.models import Idea, IdeaSource
from app.errors import AppError
from app.main import create_app
from app.runtime import active_settings
from tests.test_gateway import provider, sse


def test_http_catalog_round_trip(engine, tmp_path):
    with TestClient(
        create_app(settings=Settings(_env_file=None, data_root=tmp_path), engine=engine)
    ) as client:
        for expected in (715, 0):
            res = client.post(
                "/api/ideas/import?filename=original.csv", content=DEFAULT_CATALOG.read_bytes()
            )
            assert res.status_code == 200, res.text
            assert res.json()["new_ideas"] == expected
        assert client.get("/api/ideas?kind=csv").json()["total"] == 715
        row = client.get("/api/ideas?q=628").json()["items"][0]
        assert sorted((s["no"], s["prior_uses"]) for s in row["sources"]) == [
            ("628", 0),
            ("653", 1),
        ]
        key = row["id"]
        assert (
            client.get("/api/ideas?q=黑洞吞噬").json()["items"][0]["title"].startswith("黑洞吞噬")
        )
        assert client.get("/api/ideas?q=%25").json()["total"] < 715
        assert client.post(
            "/api/ideas/" + key + "/tags", json={"tags": ["重力", "重力"]}
        ).json() == {"tags": ["重力"]}
        assert client.get("/api/ideas?tag=重力").json()["total"] == 1
        assert client.get("/api/ideas/tags").json() == ["重力"]
        assert (
            client.post("/api/ideas/import?filename=invalid.json", content=b"[{}]").status_code
            == 422
        )
        assert (
            client.post("/api/ideas/import?filename=../hidden.csv", content=b"").status_code == 422
        )
        description = "流星轨道\n拖动地球改变卫星的轨道，保持十秒过关。"
        body = {"request_id": str(uuid4()), "description": description, "tags": ["太空"]}
        assert (
            client.post("/api/ideas/manual", json={**body, "description": "    "}).status_code
            == 422
        )
        manual = client.post("/api/ideas/manual", json=body).json()
        assert manual["new_ideas"] == 1
        assert client.post("/api/ideas/manual", json=body).json()["new_sources"] == 0
        assert (
            client.post("/api/ideas/manual", json={**body, "description": "另一个要求"}).status_code
            == 409
        )
        assert (
            client.post(
                "/api/ideas/manual",
                json={
                    **body,
                    "request_id": str(uuid4()),
                    "description": description + "！新的挑战",
                },
            ).json()["new_ideas"]
            == 1
        )
        assert (
            client.get("/api/ideas/" + manual["ids"][0] + "/related").json()[0]["title"]
            == "流星轨道"
        )
        assert client.get("/api/ideas?kind=manual").json()["total"] == 2
        assert client.get("/api/ideas").json()["total"] == 717


def test_pending_generation_is_not_retried(sessions, tmp_path):
    calls = []

    def handler(req):
        calls.append(req)
        return sse([{"content": "invalid"}])

    gateway = provider(handler)
    gateway.settings.data_root = tmp_path
    body = Generate(request_id=uuid4(), topic="rain")
    for _ in range(2):
        with pytest.raises(AppError):
            asyncio.run(generate(sessions, gateway, body))
    assert len(calls) == 1
    with sessions.begin() as db:
        assert db.scalar(select(func.count()).select_from(Idea)) == 0


@pytest.mark.skipif(os.getenv("H5_LIVE_MODEL") != "1", reason="opt-in provider calls")
def test_generate_real_ideas_and_replay(sessions, tmp_path):
    cfg = active_settings(get_settings()).model_copy(update={"data_root": tmp_path})
    gateway = Gateway(cfg)
    body = Generate(request_id=uuid4(), topic="雨后的小水洼，涟漪和节奏", count=2)
    result = asyncio.run(generate(sessions, gateway, body))
    assert result["new_ideas"] == 2 and len(result["ids"]) == 2
    assert asyncio.run(generate(sessions, gateway, body))["new_sources"] == 0
    with sessions.begin() as db:
        assert all(i.tags and len(i.description) > 12 for i in db.scalars(select(Idea)))
        assert all(s.origin["output_tokens"] > 0 for s in db.scalars(select(IdeaSource)))

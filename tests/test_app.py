from __future__ import annotations

import base64
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from ai_review_bot.app import create_app
from ai_review_bot.config import Settings


class FakeMetrics:
    def snapshot(self) -> dict[str, int]:
        return {"hooks_received": 1}


class FakeBot:
    def __init__(self) -> None:
        self.metrics = FakeMetrics()
        self.started = False
        self.closed = False
        self.payloads: list[Mapping[str, Any]] = []

    async def start(self) -> None:
        self.started = True

    async def aclose(self) -> None:
        self.closed = True

    async def handle_hook(self, payload: Mapping[str, Any]) -> str:
        self.payloads.append(payload)
        return "queued-review"


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        ado_base_url="https://ado.example",
        ado_collection="DefaultCollection",
        ado_project="project",
        ado_pat="pat",
        ado_bot_user_id="bot-user",
        webhook_secret="hook-secret",
        webhook_basic_username="ado",
        webhook_basic_password="hook-password",
        model_api_key="model-key",
        model_name="model",
        data_dir=tmp_path,
    )


def test_webhook_auth_lifespan_health_and_metrics(tmp_path: Path) -> None:
    bot = FakeBot()
    app = create_app(make_settings(tmp_path), bot)  # type: ignore[arg-type]
    basic = base64.b64encode(b"ado:hook-password").decode()

    with TestClient(app) as client:
        assert bot.started is True
        assert client.get("/healthz").json() == {"status": "ok"}
        assert client.get("/metrics").json() == {"hooks_received": 1}
        assert client.post("/hooks/azure-devops/wrong", json={}).status_code == 404
        assert client.post("/hooks/azure-devops/hook-secret", json={}).status_code == 401
        response = client.post(
            "/hooks/azure-devops/hook-secret",
            json={"id": "event-1"},
            headers={"Authorization": f"Basic {basic}"},
        )
        assert response.status_code == 202
        assert response.json() == {"result": "queued-review"}
        assert bot.payloads == [{"id": "event-1"}]

    assert bot.closed is True


def test_webhook_rejects_oversized_payload(tmp_path: Path) -> None:
    bot = FakeBot()
    app = create_app(make_settings(tmp_path), bot)  # type: ignore[arg-type]
    basic = base64.b64encode(b"ado:hook-password").decode()
    with TestClient(app) as client:
        response = client.post(
            "/hooks/azure-devops/hook-secret",
            content=b"x" * 1_000_001,
            headers={
                "Authorization": f"Basic {basic}",
                "Content-Type": "application/json",
            },
        )
        assert response.status_code == 413
        assert bot.payloads == []

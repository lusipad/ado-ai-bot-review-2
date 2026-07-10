from __future__ import annotations

import base64
import binascii
import secrets
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse

from ai_review_bot.config import Settings
from ai_review_bot.events import InvalidHookPayload
from ai_review_bot.orchestrator import ReviewBot

MAX_WEBHOOK_BYTES = 1_000_000


def create_app(settings: Settings, bot: ReviewBot) -> FastAPI:
    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await bot.start()
        try:
            yield
        finally:
            await bot.aclose()

    app = FastAPI(title="Azure DevOps AI Review Bot", version="0.1.0", lifespan=lifespan)
    app.state.review_bot = bot

    @app.get("/healthz")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/metrics")
    async def metrics() -> dict[str, int]:
        return bot.metrics.snapshot()

    @app.post("/hooks/azure-devops/{hook_secret}", status_code=status.HTTP_202_ACCEPTED)
    async def azure_devops_hook(
        hook_secret: str,
        request: Request,
        authorization: str | None = Header(default=None),
    ) -> JSONResponse:
        expected_secret = settings.webhook_secret.get_secret_value()
        if not secrets.compare_digest(hook_secret, expected_secret):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND)
        _validate_basic_auth(settings, authorization)

        content_length = request.headers.get("content-length")
        if content_length and content_length.isdigit() and int(content_length) > MAX_WEBHOOK_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="webhook payload is too large",
            )
        body = await request.body()
        if len(body) > MAX_WEBHOOK_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail="webhook payload is too large",
            )
        try:
            payload = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="invalid JSON payload") from exc
        if not isinstance(payload, Mapping):
            raise HTTPException(status_code=400, detail="webhook payload must be an object")
        try:
            result = await bot.handle_hook(_string_key_mapping(payload))
        except InvalidHookPayload as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return JSONResponse({"result": result}, status_code=status.HTTP_202_ACCEPTED)

    return app


def _validate_basic_auth(settings: Settings, authorization: str | None) -> None:
    username = settings.webhook_basic_username
    password = settings.webhook_basic_password
    if username is None or password is None:
        return
    if not authorization or not authorization.startswith("Basic "):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)
    try:
        decoded = base64.b64decode(authorization[6:], validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED) from exc
    expected = f"{username}:{password.get_secret_value()}"
    if not secrets.compare_digest(decoded, expected):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED)


def _string_key_mapping(value: Mapping[Any, Any]) -> Mapping[str, Any]:
    if not all(isinstance(key, str) for key in value):
        raise HTTPException(status_code=400, detail="webhook object keys must be strings")
    return value

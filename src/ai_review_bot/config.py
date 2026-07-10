from __future__ import annotations

import os
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_windows() -> bool:
    return os.name == "nt"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_prefix="AI_REVIEW_",
        case_sensitive=False,
        extra="ignore",
    )

    ado_base_url: str
    ado_collection: str
    ado_project: str
    ado_auth_mode: Literal["pat", "windows"] = "pat"
    ado_pat: SecretStr | None = None
    ado_bot_user_id: str

    webhook_secret: SecretStr
    webhook_basic_username: str | None = None
    webhook_basic_password: SecretStr | None = None

    model_base_url: str = "https://api.openai.com/v1"
    model_api_key: SecretStr
    model_name: str

    data_dir: Path = Path("data")
    debounce_seconds: int = Field(default=180, ge=0, le=3600)
    worker_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    max_job_attempts: int = Field(default=3, ge=1, le=10)
    max_inline_comments: int = Field(default=8, ge=1, le=20)
    listen_host: str = "0.0.0.0"
    listen_port: int = Field(default=8080, ge=1, le=65535)
    log_level: str = "INFO"

    @model_validator(mode="after")
    def validate_auth(self) -> Settings:
        if self.ado_auth_mode == "pat":
            pat = self.ado_pat.get_secret_value() if self.ado_pat is not None else ""
            if not pat.strip():
                raise ValueError("ado_pat is required when ado_auth_mode is 'pat'")
        elif not _is_windows():
            raise ValueError("ado_auth_mode 'windows' is only supported on Windows")

        has_username = self.webhook_basic_username is not None
        has_password = self.webhook_basic_password is not None
        if has_username != has_password:
            raise ValueError(
                "webhook_basic_username and webhook_basic_password must be set together"
            )
        return self

    @property
    def database_path(self) -> Path:
        return self.data_dir / "review-bot.sqlite3"

    @property
    def repository_cache_dir(self) -> Path:
        return self.data_dir / "repositories"

    def repository_url(self, project: str, repository_id: str) -> str:
        base = self.ado_base_url.rstrip("/")
        collection = quote(self.ado_collection, safe="")
        project_part = quote(project, safe="")
        repository = quote(repository_id, safe="")
        return f"{base}/{collection}/{project_part}/_git/{repository}"

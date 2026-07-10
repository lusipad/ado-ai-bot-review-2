from pathlib import Path

import pytest
from pydantic import ValidationError

import ai_review_bot.config as config_module
from ai_review_bot.config import Settings


def base_values(tmp_path: Path) -> dict[str, object]:
    return {
        "ado_base_url": "https://ado.example",
        "ado_collection": "DefaultCollection",
        "ado_project": "project",
        "ado_bot_user_id": "bot",
        "webhook_secret": "hook",
        "model_api_key": "model-key",
        "model_name": "model",
        "data_dir": tmp_path,
    }


def test_pat_mode_requires_a_pat(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="ado_pat is required"):
        Settings(**base_values(tmp_path))  # type: ignore[arg-type]


def test_windows_mode_uses_process_identity_without_pat(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_module, "_is_windows", lambda: True)
    settings = Settings(
        **base_values(tmp_path),
        ado_auth_mode="windows",
    )  # type: ignore[arg-type]
    assert settings.ado_auth_mode == "windows"
    assert settings.ado_pat is None


def test_windows_mode_is_rejected_on_non_windows_hosts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config_module, "_is_windows", lambda: False)
    with pytest.raises(ValidationError, match="only supported on Windows"):
        Settings(
            **base_values(tmp_path),
            ado_auth_mode="windows",
        )  # type: ignore[arg-type]

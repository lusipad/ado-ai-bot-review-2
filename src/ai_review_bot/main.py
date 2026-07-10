from __future__ import annotations

import base64
import logging

import uvicorn

from ai_review_bot.app import create_app
from ai_review_bot.azure_devops import AzureDevOpsClient
from ai_review_bot.config import Settings
from ai_review_bot.git_repo import GitRepoManager
from ai_review_bot.model_gateway import OpenAICompatibleModel
from ai_review_bot.orchestrator import ReviewBot
from ai_review_bot.review_engine import ReviewEngine
from ai_review_bot.storage import JobStore


def build_bot(settings: Settings) -> ReviewBot:
    pat = settings.ado_pat.get_secret_value() if settings.ado_pat is not None else None
    http_extra_header = None
    if settings.ado_auth_mode == "pat":
        if not pat:
            raise ValueError("Azure DevOps PAT authentication requires a non-empty PAT")
        git_auth = base64.b64encode(f":{pat}".encode()).decode()
        http_extra_header = f"Authorization: Basic {git_auth}"

    repo_manager = GitRepoManager(
        settings.repository_cache_dir,
        http_extra_header=http_extra_header,
    )
    model = OpenAICompatibleModel(
        base_url=settings.model_base_url,
        api_key=settings.model_api_key.get_secret_value(),
        model=settings.model_name,
    )
    review_engine = ReviewEngine(repo_manager, model, max_findings=50)
    azure_devops = AzureDevOpsClient(
        settings.ado_base_url,
        settings.ado_collection,
        pat,
        auth_mode=settings.ado_auth_mode,
    )
    store = JobStore(settings.database_path)
    return ReviewBot(settings, store, azure_devops, review_engine)


def run() -> None:
    settings = Settings()  # type: ignore[call-arg]
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    app = create_app(settings, build_bot(settings))
    uvicorn.run(app, host=settings.listen_host, port=settings.listen_port)


if __name__ == "__main__":
    run()

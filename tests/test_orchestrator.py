from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from ai_review_bot.config import Settings
from ai_review_bot.models import PullRequestRef, ReviewFinding, ReviewResult, Severity
from ai_review_bot.orchestrator import ReviewBot
from ai_review_bot.storage import JobStore


@dataclass(frozen=True)
class FakeAssessment:
    should_review: bool
    reasons: tuple[str, ...]


class FakeEngine:
    def __init__(self, *, should_review: bool = True) -> None:
        self.should_review = should_review
        self.review_calls = 0
        self.answer_calls = 0
        self.on_review: Any = None
        self.review_kwargs: list[dict[str, Any]] = []
        self.assess_kwargs: list[dict[str, Any]] = []

    def assess(self, *_: Any, **kwargs: Any) -> FakeAssessment:
        self.assess_kwargs.append(kwargs)
        reasons = ("high-risk path",) if self.should_review else ("docs only",)
        return FakeAssessment(self.should_review, reasons)

    async def review(self, *_: Any, **kwargs: Any) -> ReviewResult:
        self.review_calls += 1
        self.review_kwargs.append(kwargs)
        if self.on_review is not None:
            self.on_review()
        return ReviewResult(
            summary="发现一个跨文件并发问题。",
            findings=(
                ReviewFinding(
                    severity=Severity.HIGH,
                    confidence=0.96,
                    title="未受保护的共享状态",
                    evidence="handler 会并发修改 cache。",
                    impact="请求可能覆盖彼此的更新。",
                    suggestion="复用模块已有的 lock。",
                    fingerprint="race:src/app.py:12",
                    path="src/app.py",
                    line=12,
                ),
            ),
            inspected_paths=("src/app.py", "src/cache.py", "tests/test_cache.py"),
        )

    async def answer(self, *_: Any, **__: Any) -> str:
        self.answer_calls += 1
        return "这里可能死锁，因为两个调用路径以相反顺序获取锁。"


class ManyFindingsEngine(FakeEngine):
    async def review(self, *_: Any, **__: Any) -> ReviewResult:
        self.review_calls += 1
        findings = tuple(
            ReviewFinding(
                severity=Severity.MEDIUM,
                confidence=0.9,
                title=f"Issue {index}",
                evidence=f"Evidence {index}",
                impact=f"Impact {index}",
                suggestion=f"Suggestion {index}",
                fingerprint=f"issue-{index}",
                path="src/app.py",
                line=10 + index,
            )
            for index in range(3)
        )
        return ReviewResult("Three issues found.", findings, ("src/app.py",))


class FakeAzureDevOps:
    def __init__(self, pr: PullRequestRef) -> None:
        self.current_pr = pr
        self.get_pr_calls = 0
        self.statuses: list[tuple[str, str]] = []
        self.created_threads: list[dict[str, Any]] = []
        self.replies: list[dict[str, Any]] = []
        self.updated_threads: list[tuple[int, str]] = []
        self.threads: list[dict[str, Any]] = []

    async def get_pull_request(self, *_: Any) -> PullRequestRef:
        self.get_pr_calls += 1
        return self.current_pr

    async def set_pull_request_status(
        self, _project: str, _repository: str, _pr: int, state: str, description: str, **_: Any
    ) -> dict[str, Any]:
        self.statuses.append((state, description))
        return {"id": len(self.statuses)}

    async def list_threads(self, *_: Any) -> list[dict[str, Any]]:
        return self.threads

    async def list_iterations(self, *_: Any) -> list[dict[str, Any]]:
        return [{"id": 2}]

    async def list_iteration_changes(self, *_: Any) -> list[dict[str, Any]]:
        return [{"changeTrackingId": 5, "item": {"path": "/src/app.py"}}]

    async def create_thread(self, *_: Any, **kwargs: Any) -> dict[str, Any]:
        thread_id = len(self.created_threads) + 100
        self.created_threads.append({"content": _[3], **kwargs, "id": thread_id})
        return {"id": thread_id}

    async def reply_to_thread(self, *_: Any, **kwargs: Any) -> dict[str, Any]:
        self.replies.append({"content": _[4], "thread_id": _[3], **kwargs})
        return {"id": len(self.replies)}

    async def update_thread_status(self, *_: Any) -> dict[str, Any]:
        self.updated_threads.append((int(_[3]), str(_[4])))
        return {"id": _[3]}


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        ado_base_url="https://ado.example",
        ado_collection="DefaultCollection",
        ado_project="project",
        ado_pat="pat",
        ado_bot_user_id="bot-user",
        webhook_secret="secret",
        model_api_key="model-key",
        model_name="model",
        data_dir=tmp_path,
        debounce_seconds=0,
    )


def make_pr(commit: str = "a" * 40, *, draft: bool = False) -> PullRequestRef:
    return PullRequestRef(
        project_id="project",
        repository_id="repo",
        pull_request_id=42,
        source_commit=commit,
        target_commit="b" * 40,
        source_branch="refs/heads/feature",
        target_branch="refs/heads/main",
        is_draft=draft,
    )


def pull_request_event(event_id: str) -> dict[str, Any]:
    return {
        "id": event_id,
        "eventType": "git.pullrequest.updated",
        "resource": {
            "pullRequestId": 42,
            "repository": {"id": "repo"},
        },
        "resourceContainers": {"project": {"id": "project"}},
    }


def comment_event(event_id: str, content: str, author: str = "developer") -> dict[str, Any]:
    return {
        "id": event_id,
        "eventType": "ms.vss-code.git-pullrequest-comment-event",
        "resource": {
            "id": 7,
            "comment": {"id": 3, "author": {"id": author}, "content": content},
            "pullRequest": {
                "pullRequestId": 42,
                "repository": {"id": "repo"},
            },
            "threadContext": {
                "filePath": "/src/app.py",
                "rightFileStart": {"line": 12},
            },
        },
        "resourceContainers": {"project": {"id": "project"}},
    }


@pytest.mark.asyncio
async def test_auto_review_posts_inline_and_summary(tmp_path: Path) -> None:
    pr = make_pr()
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    azure = FakeAzureDevOps(pr)
    engine = FakeEngine()
    bot = ReviewBot(make_settings(tmp_path), store, azure, engine)  # type: ignore[arg-type]
    try:
        assert await bot.handle_hook(pull_request_event("event-1")) == "queued-review"
        assert await bot.run_once() is True
        assert engine.review_calls == 1
        assert [state for state, _ in azure.statuses] == ["pending", "succeeded"]
        assert len(azure.created_threads) == 2
        inline = azure.created_threads[0]
        assert inline["path"] == "src/app.py"
        assert inline["change_tracking_id"] == 5
        assert "AI 深度审查" in azure.created_threads[1]["content"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_low_risk_review_does_not_call_model(tmp_path: Path) -> None:
    pr = make_pr()
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    azure = FakeAzureDevOps(pr)
    engine = FakeEngine(should_review=False)
    bot = ReviewBot(make_settings(tmp_path), store, azure, engine)  # type: ignore[arg-type]
    try:
        await bot.handle_hook(pull_request_event("event-1"))
        await bot.run_once()
        assert engine.review_calls == 0
        assert azure.statuses[0][0] == "notApplicable"
        assert azure.created_threads == []
    finally:
        store.close()


@pytest.mark.asyncio
async def test_inline_budget_keeps_remaining_findings_in_summary(tmp_path: Path) -> None:
    pr = make_pr()
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    azure = FakeAzureDevOps(pr)
    engine = ManyFindingsEngine()
    settings = make_settings(tmp_path)
    settings.max_inline_comments = 2
    bot = ReviewBot(settings, store, azure, engine)  # type: ignore[arg-type]
    try:
        await bot.handle_hook(pull_request_event("event-budget"))
        await bot.run_once()
        inline_threads = [item for item in azure.created_threads if "path" in item]
        summary_threads = [item for item in azure.created_threads if "path" not in item]
        assert len(inline_threads) == 2
        assert len(summary_threads) == 1
        assert "Issue 2" in summary_threads[0]["content"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_comment_question_is_the_only_comment_that_calls_model(tmp_path: Path) -> None:
    pr = make_pr()
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    azure = FakeAzureDevOps(pr)
    azure.threads = [
        {
            "id": 7,
            "comments": [
                {"content": "/ai-review ask 为什么会死锁？"},
                {"content": "补充：问题发生在线程池中。"},
            ],
        }
    ]
    engine = FakeEngine()
    bot = ReviewBot(make_settings(tmp_path), store, azure, engine)  # type: ignore[arg-type]
    try:
        assert await bot.handle_hook(comment_event("regular", "looks good")) == "ignored-comment"
        assert engine.answer_calls == 0
        assert (
            await bot.handle_hook(comment_event("question", "/ai-review ask 为什么会死锁？"))
            == "queued-command"
        )
        await bot.run_once()
        assert engine.answer_calls == 1
        assert len(azure.replies) == 2  # acknowledgement and answer
        assert "可能死锁" in azure.replies[-1]["content"]
    finally:
        store.close()


@pytest.mark.asyncio
async def test_multiple_pushes_coalesce_and_stale_result_is_not_published(tmp_path: Path) -> None:
    first = make_pr("a" * 40)
    second = make_pr("c" * 40)
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    azure = FakeAzureDevOps(first)
    engine = FakeEngine()
    bot = ReviewBot(make_settings(tmp_path), store, azure, engine)  # type: ignore[arg-type]
    try:
        await bot.handle_hook(pull_request_event("event-1"))
        azure.current_pr = second
        await bot.handle_hook(pull_request_event("event-2"))
        await bot.run_once()
        assert engine.review_calls == 1
        assert bot.metrics.reviews_completed == 1

        third = make_pr("d" * 40)
        fourth = make_pr("e" * 40)
        azure.current_pr = third
        assert await bot.handle_hook(pull_request_event("event-3")) == "queued-review"
        comments_before_stale_run = len(azure.created_threads)

        def move_head() -> None:
            azure.current_pr = fourth

        engine.on_review = move_head
        await bot.run_once()
        assert len(azure.created_threads) == comments_before_stale_run
        assert engine.review_kwargs[-1]["review_base_commit"] == second.source_commit
        existing = engine.review_kwargs[-1]["existing_findings"]
        assert existing[0].fingerprint == "race:src/app.py:12"
        assert bot.metrics.jobs_enqueued >= 3
    finally:
        store.close()

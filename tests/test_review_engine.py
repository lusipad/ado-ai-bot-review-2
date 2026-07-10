from __future__ import annotations

import subprocess
from collections.abc import Mapping
from pathlib import Path

import pytest

from ai_review_bot.git_repo import DiffStat, GitRepoManager, UnsafePathError
from ai_review_bot.models import ReviewFinding, Severity
from ai_review_bot.review_engine import (
    ReviewEngine,
    ReviewRequest,
    RiskClassifier,
)


def run_git(repository: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def commit_all(repository: Path, message: str) -> str:
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", message)
    return run_git(repository, "rev-parse", "HEAD")


def make_repository(tmp_path: Path) -> tuple[Path, str, str]:
    repository = tmp_path / "source"
    repository.mkdir()
    run_git(repository, "init")
    run_git(repository, "config", "user.email", "review@example.test")
    run_git(repository, "config", "user.name", "Review Test")
    (repository / "src").mkdir()
    (repository / "src" / "app.py").write_text(
        "\n".join(f"value_{index} = {index}" for index in range(1, 13)) + "\n",
        encoding="utf-8",
    )
    (repository / "src" / "helper.py").write_text(
        "def helper_only(value: int) -> int:\n    return value + 1\n",
        encoding="utf-8",
    )
    (repository / "src" / "settings.py").write_text(
        'api_key = "super-secret-value"\n',
        encoding="utf-8",
    )
    target = commit_all(repository, "base")

    app = repository / "src" / "app.py"
    content = app.read_text(encoding="utf-8").replace("value_4 = 4", "value_4 = 40")
    app.write_text(content, encoding="utf-8")
    source = commit_all(repository, "change app")
    return repository, target, source


def valid_finding(index: int) -> dict[str, object]:
    return {
        "severity": "HIGH" if index % 2 == 0 else "medium",
        "confidence": 0.9,
        "title": f"Issue {index}",
        "evidence": "The changed value violates the helper contract.",
        "impact": "The computed result can be incorrect.",
        "suggestion": "Use the existing helper before storing the value.",
        "path": "/src/app.py",
        "line": index + 1,
    }


class FakeModel:
    def __init__(self) -> None:
        self.review_request: ReviewRequest | None = None
        self.answer_request: ReviewRequest | None = None
        self.secret_seen = ""

    async def review(self, request: ReviewRequest) -> Mapping[str, object]:
        self.review_request = request
        assert "value_4 = 40" in request.diff
        assert request.changed_files == ("src/app.py",)
        assert "helper_only" in request.tools.read_file("src/helper.py")
        assert request.tools.search_code("helper_only")[0].path == "src/helper.py"
        self.secret_seen = request.tools.read_file("src/settings.py")
        with pytest.raises(UnsafePathError):
            request.tools.read_file("../outside.py")

        low = valid_finding(0) | {"severity": "low"}
        invalid_confidence = valid_finding(0) | {"confidence": 1.5}
        unsafe_path = valid_finding(0) | {"path": "../outside.py"}
        return {
            "summary": "  Deep review complete.  ",
            "findings": [low, invalid_confidence, unsafe_path]
            + [valid_finding(index) for index in range(9)],
        }

    async def answer(self, request: ReviewRequest) -> str | Mapping[str, object]:
        self.answer_request = request
        assert "helper_only" in request.tools.read_file("src/helper.py")
        return {"answer": "  The helper establishes the expected invariant.  "}


class IncrementalModel:
    def __init__(self) -> None:
        self.request: ReviewRequest | None = None

    async def review(self, request: ReviewRequest) -> Mapping[str, object]:
        self.request = request
        return {
            "summary": "Incremental review complete.",
            "findings": [valid_finding(index) for index in range(5)],
        }

    async def answer(self, request: ReviewRequest) -> str | Mapping[str, object]:
        raise AssertionError("answer should not be called")


@pytest.mark.asyncio
async def test_review_uses_full_exact_commit_context_and_normalises_findings(
    tmp_path: Path,
) -> None:
    repository, target, source = make_repository(tmp_path)
    model = FakeModel()
    engine = ReviewEngine(GitRepoManager(tmp_path / "cache"), model)

    result = await engine.review(repository, source, target)

    assert result.summary == "Deep review complete."
    assert len(result.findings) == 8
    assert {finding.severity for finding in result.findings} == {
        Severity.HIGH,
        Severity.MEDIUM,
    }
    assert all(finding.path == "src/app.py" and finding.line for finding in result.findings)
    assert all(len(finding.fingerprint) == 32 for finding in result.findings)
    assert "src/helper.py" in result.inspected_paths
    assert "src/helper.py" not in model.review_request.changed_files  # type: ignore[union-attr]
    assert "super-secret-value" not in model.secret_seen
    assert "[REDACTED]" in model.secret_seen


@pytest.mark.parametrize(
    "path",
    [
        "src/auth/permissions.py",
        "db/migrations/0001.sql",
        "package.json",
        "src/api/routes.py",
        "src/concurrency/worker.py",
        ".github/workflows/ci.yml",
    ],
)
def test_risk_classifier_reviews_sensitive_paths(path: str) -> None:
    assessment = RiskClassifier().assess((path,), DiffStat(1, 1, 1))
    assert assessment.should_review is True
    assert assessment.reasons


def test_risk_classifier_skips_drafts_and_low_value_changes_and_uses_thresholds() -> None:
    classifier = RiskClassifier()

    assert not classifier.assess(("src/auth.py",), DiffStat(1, 500, 0), is_draft=True).should_review
    assert not classifier.assess(
        ("README.md", "dist/app.min.js"),
        DiffStat(2, 500, 0),
    ).should_review
    assert not classifier.assess(("src/widget.py",), DiffStat(1, 20, 10)).should_review
    assert classifier.assess(
        tuple(f"src/module_{index}.py" for index in range(10)),
        DiffStat(10, 10, 10),
    ).should_review
    assert classifier.assess(("src/widget.py",), DiffStat(1, 250, 150)).should_review


def test_engine_assess_uses_repository_diff(tmp_path: Path) -> None:
    repository, target, source = make_repository(tmp_path)
    engine = ReviewEngine(GitRepoManager(tmp_path / "cache"), FakeModel())

    assert engine.assess(repository, source, target).should_review is False

    (repository / "package.json").write_text('{"dependencies": {}}\n', encoding="utf-8")
    dependency_commit = commit_all(repository, "change dependencies")
    assessment = engine.assess(repository, dependency_commit, source)
    assert assessment.should_review is True
    assert any("dependency" in reason for reason in assessment.reasons)


@pytest.mark.asyncio
async def test_incremental_review_uses_last_reviewed_commit_and_existing_findings(
    tmp_path: Path,
) -> None:
    repository, target, _ = make_repository(tmp_path)
    (repository / "package.json").write_text('{"dependencies": {}}\n', encoding="utf-8")
    reviewed_commit = commit_all(repository, "reviewed dependency change")
    app = repository / "src" / "app.py"
    app.write_text(
        app.read_text(encoding="utf-8").replace("value_8 = 8", "value_8 = 80"),
        encoding="utf-8",
    )
    source_commit = commit_all(repository, "incremental app change")
    existing = ReviewFinding(
        severity=Severity.HIGH,
        confidence=0.95,
        title="Existing issue",
        evidence="Previously confirmed evidence.",
        impact="The issue is still open.",
        suggestion="Keep tracking it until fixed.",
        fingerprint="existing:src/app.py:4",
        path="src/app.py",
        line=4,
    )
    model = IncrementalModel()
    engine = ReviewEngine(GitRepoManager(tmp_path / "cache"), model, max_findings=2)

    assert engine.assess(repository, source_commit, target).should_review is True
    assert engine.assess(
        repository,
        source_commit,
        target,
        review_base_commit=reviewed_commit,
    ).should_review is False
    result = await engine.review(
        repository,
        source_commit,
        target,
        review_base_commit=reviewed_commit,
        existing_findings=(existing,),
    )

    assert model.request is not None
    assert model.request.target_commit == target
    assert model.request.diff_base_commit == reviewed_commit
    assert model.request.existing_findings == (existing,)
    assert model.request.changed_files == ("src/app.py",)
    assert "value_8 = 80" in model.request.diff
    assert "package.json" not in model.request.diff
    assert len(result.findings) == 2


@pytest.mark.asyncio
async def test_answer_passes_thread_context_and_conversation_with_safe_tools(
    tmp_path: Path,
) -> None:
    repository, target, source = make_repository(tmp_path)
    model = FakeModel()
    engine = ReviewEngine(GitRepoManager(tmp_path / "cache"), model)

    answer = await engine.answer(
        repository,
        source,
        target,
        question="Why is this unsafe?",
        file_path="/src/app.py",
        line=4,
        conversation=("user: Please explain", "assistant: Looking into it"),
    )

    assert answer == "The helper establishes the expected invariant."
    assert model.answer_request is not None
    assert model.answer_request.question == "Why is this unsafe?"
    assert model.answer_request.file_path == "src/app.py"
    assert model.answer_request.line == 4
    assert model.answer_request.conversation == (
        "user: Please explain",
        "assistant: Looking into it",
    )

    with pytest.raises(ValueError, match="safe repository-relative"):
        await engine.answer(
            repository,
            source,
            target,
            question="Read outside",
            file_path="../outside.py",
        )

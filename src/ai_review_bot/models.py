from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class JobKind(StrEnum):
    REVIEW = "review"
    RECHECK = "recheck"
    QUESTION = "question"


class JobState(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"


class Severity(StrEnum):
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"


@dataclass(frozen=True, slots=True)
class PullRequestRef:
    project_id: str
    repository_id: str
    pull_request_id: int
    source_commit: str
    target_commit: str
    source_branch: str = ""
    target_branch: str = ""
    is_draft: bool = False


@dataclass(frozen=True, slots=True)
class CommentContext:
    thread_id: int
    comment_id: int
    author_id: str
    content: str
    file_path: str | None = None
    line: int | None = None


@dataclass(frozen=True, slots=True)
class ReviewFinding:
    severity: Severity
    confidence: float
    title: str
    evidence: str
    impact: str
    suggestion: str
    fingerprint: str
    path: str | None = None
    line: int | None = None


@dataclass(frozen=True, slots=True)
class ReviewResult:
    summary: str
    findings: tuple[ReviewFinding, ...] = ()
    inspected_paths: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class ReviewJob:
    id: int
    event_id: str
    kind: JobKind
    pr: PullRequestRef
    run_after: datetime
    state: JobState
    attempts: int = 0
    question: str | None = None
    thread_id: int | None = None
    comment_id: int | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def now() -> datetime:
        return datetime.now(UTC)

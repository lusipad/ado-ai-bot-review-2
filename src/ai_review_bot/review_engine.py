from __future__ import annotations

import hashlib
import inspect
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Protocol

from ai_review_bot.git_repo import (
    DiffStat,
    GitRepoError,
    GitRepoManager,
    RepositoryCheckout,
    SearchMatch,
)
from ai_review_bot.models import ReviewFinding, ReviewResult, Severity


class InvalidModelResponseError(ValueError):
    """Raised when a model response cannot be converted into a review result."""


@dataclass(frozen=True, slots=True)
class RiskAssessment:
    should_review: bool
    reasons: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ReviewRequest:
    source_commit: str
    target_commit: str
    diff_base_commit: str
    diff: str
    changed_files: tuple[str, ...]
    diff_stat: DiffStat
    tools: ReviewTools
    existing_findings: tuple[ReviewFinding, ...] = ()
    question: str | None = None
    file_path: str | None = None
    line: int | None = None
    conversation: tuple[str, ...] = ()


class ReviewModel(Protocol):
    async def review(self, request: ReviewRequest) -> Mapping[str, object]: ...

    async def answer(self, request: ReviewRequest) -> str | Mapping[str, object]: ...


class ReviewTools:
    """The complete, deliberately read-only tool surface exposed to the model."""

    def __init__(self, checkout: RepositoryCheckout) -> None:
        self._checkout = checkout
        self._inspected_paths: dict[str, None] = {}

    @property
    def inspected_paths(self) -> tuple[str, ...]:
        return tuple(self._inspected_paths)

    def read_file(self, path: str, *, max_bytes: int | None = None) -> str:
        content = self._checkout.read_file(path, max_bytes=max_bytes)
        self._inspected_paths[path.replace("\\", "/")] = None
        return content

    def search_code(
        self,
        query: str,
        *,
        paths: Sequence[str] | None = None,
        max_results: int = 50,
        case_sensitive: bool = False,
        regex: bool = False,
    ) -> tuple[SearchMatch, ...]:
        matches = self._checkout.search_code(
            query,
            paths=paths,
            max_results=max_results,
            case_sensitive=case_sensitive,
            regex=regex,
        )
        for match in matches:
            self._inspected_paths[match.path] = None
        return matches


class RiskClassifier:
    """Decide whether a pull request is worth an automatic deep review."""

    def __init__(self, *, file_threshold: int = 10, line_threshold: int = 400) -> None:
        if file_threshold < 1 or line_threshold < 1:
            raise ValueError("risk thresholds must be positive")
        self._file_threshold = file_threshold
        self._line_threshold = line_threshold

    def assess(
        self,
        changed_files: Sequence[str],
        diff_stat: DiffStat,
        *,
        is_draft: bool = False,
    ) -> RiskAssessment:
        if is_draft:
            return RiskAssessment(False, ("draft pull request",))

        paths = tuple(_classification_path(path) for path in changed_files)
        if not paths:
            return RiskAssessment(False, ("no changed files",))
        if all(_is_documentation(path) or _is_generated(path) for path in paths):
            return RiskAssessment(
                False,
                ("only documentation or generated files changed",),
            )

        reasons: list[str] = []
        if diff_stat.files_changed >= self._file_threshold:
            reasons.append(f"at least {self._file_threshold} files changed")
        if diff_stat.changed_lines >= self._line_threshold:
            reasons.append(f"at least {self._line_threshold} lines changed")

        categories = (
            ("security or permission-sensitive paths changed", _is_security_path),
            ("database migration paths changed", _is_migration_path),
            ("dependency manifests or locks changed", _is_dependency_path),
            ("public API paths changed", _is_api_path),
            ("concurrency-sensitive paths changed", _is_concurrency_path),
            ("CI or deployment paths changed", _is_ci_or_deployment_path),
        )
        for reason, predicate in categories:
            if any(predicate(path) for path in paths):
                reasons.append(reason)

        if reasons:
            return RiskAssessment(True, tuple(reasons))
        return RiskAssessment(False, ("below automatic review risk thresholds",))


class ReviewEngine:
    def __init__(
        self,
        repositories: GitRepoManager,
        model: ReviewModel,
        *,
        risk_classifier: RiskClassifier | None = None,
        max_findings: int = 8,
    ) -> None:
        if max_findings < 1:
            raise ValueError("max_findings must be positive")
        self._repositories = repositories
        self._model = model
        self._risk_classifier = risk_classifier or RiskClassifier()
        self._max_findings = max_findings

    async def aclose(self) -> None:
        close = getattr(self._model, "aclose", None)
        if not callable(close):
            return
        result = close()
        if inspect.isawaitable(result):
            await result

    def assess(
        self,
        remote_url: str | Path,
        source_commit: str,
        target_commit: str,
        *,
        is_draft: bool = False,
        fetch_ref: str | None = None,
        review_base_commit: str | None = None,
    ) -> RiskAssessment:
        if is_draft:
            return self._risk_classifier.assess((), DiffStat(0, 0, 0), is_draft=True)
        with self._repositories.checkout(
            remote_url,
            source_commit,
            fetch_ref=fetch_ref,
        ) as checkout:
            diff_base_commit = review_base_commit or target_commit
            return self._risk_classifier.assess(
                checkout.changed_files(diff_base_commit),
                checkout.diff_stat(diff_base_commit),
            )

    async def review(
        self,
        remote_url: str | Path,
        source_commit: str,
        target_commit: str,
        *,
        is_draft: bool = False,
        fetch_ref: str | None = None,
        review_base_commit: str | None = None,
        existing_findings: Sequence[ReviewFinding] = (),
    ) -> ReviewResult:
        with self._repositories.checkout(
            remote_url,
            source_commit,
            fetch_ref=fetch_ref,
        ) as checkout:
            tools = ReviewTools(checkout)
            request = _make_request(
                checkout,
                target_commit,
                review_base_commit or target_commit,
                tools,
                existing_findings=tuple(existing_findings),
            )
            response = await self._model.review(request)
            return _normalise_review_response(response, tools, self._max_findings)

    async def answer(
        self,
        remote_url: str | Path,
        source_commit: str,
        target_commit: str,
        question: str,
        *,
        file_path: str | None = None,
        line: int | None = None,
        conversation: Sequence[str] = (),
        fetch_ref: str | None = None,
    ) -> str:
        if not isinstance(question, str) or not question.strip():
            raise ValueError("question must not be empty")
        if line is not None and (not isinstance(line, int) or isinstance(line, bool) or line < 1):
            raise ValueError("line must be a positive integer")
        if file_path is None and line is not None:
            raise ValueError("line requires file_path")
        if not all(isinstance(message, str) for message in conversation):
            raise ValueError("conversation entries must be strings")
        normalised_path = _normalise_comment_path(file_path)
        if file_path is not None and normalised_path is None:
            raise ValueError("file_path must be a safe repository-relative path")

        with self._repositories.checkout(
            remote_url,
            source_commit,
            fetch_ref=fetch_ref,
        ) as checkout:
            tools = ReviewTools(checkout)
            if normalised_path is not None:
                tools.read_file(normalised_path)
            request = _make_request(
                checkout,
                target_commit,
                target_commit,
                tools,
                question=question.strip(),
                file_path=normalised_path,
                line=line,
                conversation=tuple(conversation),
            )
            response = await self._model.answer(request)
            return _normalise_answer(response)


def _make_request(
    checkout: RepositoryCheckout,
    target_commit: str,
    diff_base_commit: str,
    tools: ReviewTools,
    *,
    existing_findings: tuple[ReviewFinding, ...] = (),
    question: str | None = None,
    file_path: str | None = None,
    line: int | None = None,
    conversation: tuple[str, ...] = (),
) -> ReviewRequest:
    return ReviewRequest(
        source_commit=checkout.commit,
        target_commit=target_commit,
        diff_base_commit=diff_base_commit,
        diff=checkout.diff(diff_base_commit),
        changed_files=checkout.changed_files(diff_base_commit),
        diff_stat=checkout.diff_stat(diff_base_commit),
        tools=tools,
        existing_findings=existing_findings,
        question=question,
        file_path=file_path,
        line=line,
        conversation=conversation,
    )


def _normalise_review_response(
    response: Mapping[str, object],
    tools: ReviewTools,
    max_findings: int,
) -> ReviewResult:
    if not isinstance(response, Mapping):
        raise InvalidModelResponseError("review response must be a mapping")

    summary = response.get("summary", "")
    if not isinstance(summary, str):
        summary = str(summary)
    summary = summary.strip() or "AI review completed."

    raw_findings = response.get("findings", ())
    if not isinstance(raw_findings, Sequence) or isinstance(raw_findings, (str, bytes)):
        raise InvalidModelResponseError("review findings must be a sequence")

    findings: list[ReviewFinding] = []
    for raw_finding in raw_findings:
        if len(findings) >= max_findings:
            break
        finding = _normalise_finding(raw_finding, tools)
        if finding is not None:
            findings.append(finding)
    return ReviewResult(
        summary=summary,
        findings=tuple(findings),
        inspected_paths=tools.inspected_paths,
    )


def _normalise_finding(
    raw_finding: object,
    tools: ReviewTools,
) -> ReviewFinding | None:
    if not isinstance(raw_finding, Mapping):
        return None

    raw_severity = raw_finding.get("severity")
    if not isinstance(raw_severity, str):
        return None
    try:
        severity = Severity(raw_severity.strip().lower())
    except ValueError:
        return None
    if severity is Severity.LOW:
        return None

    confidence = raw_finding.get("confidence")
    if (
        not isinstance(confidence, (int, float))
        or isinstance(confidence, bool)
        or not math.isfinite(float(confidence))
        or not 0 <= float(confidence) <= 1
    ):
        return None

    raw_path = raw_finding.get("path")
    raw_line = raw_finding.get("line")
    path = _normalise_comment_path(raw_path)
    line: int | None = None
    if raw_path is not None or raw_line is not None:
        if (
            path is None
            or not isinstance(raw_line, int)
            or isinstance(raw_line, bool)
            or raw_line < 1
        ):
            return None
        line = raw_line
        try:
            content = tools.read_file(path)
        except (GitRepoError, OSError, ValueError):
            return None
        if line > max(1, len(content.splitlines())):
            return None

    title = _required_text(raw_finding.get("title"))
    evidence = _required_text(raw_finding.get("evidence"))
    impact = _required_text(raw_finding.get("impact"))
    suggestion = _required_text(raw_finding.get("suggestion"))
    if title is None or evidence is None or impact is None or suggestion is None:
        return None

    fingerprint = _required_text(raw_finding.get("fingerprint"))
    if fingerprint is None:
        material = "\0".join((severity.value, path or "", str(line or ""), title, evidence))
        fingerprint = hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]

    return ReviewFinding(
        severity=severity,
        confidence=float(confidence),
        title=title,
        evidence=evidence,
        impact=impact,
        suggestion=suggestion,
        fingerprint=fingerprint,
        path=path,
        line=line,
    )


def _normalise_answer(response: str | Mapping[str, object]) -> str:
    answer: object
    if isinstance(response, str):
        answer = response
    elif isinstance(response, Mapping):
        answer = response.get("answer")
    else:
        raise InvalidModelResponseError("answer response must be text or a mapping")
    if not isinstance(answer, str) or not answer.strip():
        raise InvalidModelResponseError("answer response must contain non-empty text")
    return answer.strip()


def _required_text(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _normalise_comment_path(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value or "\x00" in value:
        return None
    path = value.replace("\\", "/")
    if path.startswith("//"):
        return None
    if path.startswith("/"):
        path = path[1:]
    pure_path = PurePosixPath(path)
    if (
        not path
        or pure_path.is_absolute()
        or any(part in {"", ".", ".."} for part in pure_path.parts)
        or (len(path) >= 2 and path[1] == ":")
    ):
        return None
    return pure_path.as_posix()


def _classification_path(path: str) -> str:
    return path.replace("\\", "/").lstrip("/").lower()


def _path_parts(path: str) -> set[str]:
    return set(PurePosixPath(path).parts)


def _is_documentation(path: str) -> bool:
    pure_path = PurePosixPath(path)
    parts = _path_parts(path)
    if "docs" in parts or "documentation" in parts:
        return True
    if pure_path.suffix in {".md", ".markdown", ".rst", ".adoc"}:
        return True
    return pure_path.stem in {
        "readme",
        "license",
        "changelog",
        "contributing",
        "code_of_conduct",
    }


def _is_generated(path: str) -> bool:
    pure_path = PurePosixPath(path)
    parts = _path_parts(path)
    name = pure_path.name
    return bool(
        parts & {"dist", "generated", "coverage", ".next"}
        or name.endswith((".generated.cs", ".g.cs", ".designer.cs", ".min.js", ".min.css"))
        or pure_path.suffix == ".map"
    )


def _contains_token(path: str, tokens: set[str]) -> bool:
    parts = _path_parts(path)
    stem_tokens = set(PurePosixPath(path).stem.replace("-", "_").split("_"))
    return bool((parts | stem_tokens) & tokens)


def _is_security_path(path: str) -> bool:
    return _contains_token(
        path,
        {
            "auth",
            "authentication",
            "authorization",
            "identity",
            "permission",
            "permissions",
            "policy",
            "roles",
            "security",
        },
    )


def _is_migration_path(path: str) -> bool:
    return _contains_token(path, {"migrate", "migration", "migrations"})


def _is_dependency_path(path: str) -> bool:
    name = PurePosixPath(path).name
    return name in {
        "cargo.lock",
        "cargo.toml",
        "composer.json",
        "composer.lock",
        "gemfile",
        "gemfile.lock",
        "go.mod",
        "go.sum",
        "package-lock.json",
        "package.json",
        "pnpm-lock.yaml",
        "poetry.lock",
        "pom.xml",
        "pyproject.toml",
        "requirements.txt",
        "yarn.lock",
    } or name.startswith("requirements-")


def _is_api_path(path: str) -> bool:
    return _contains_token(path, {"api", "openapi", "routes", "swagger"})


def _is_concurrency_path(path: str) -> bool:
    return _contains_token(
        path,
        {"concurrency", "concurrent", "deadlock", "lock", "queue", "thread", "worker"},
    )


def _is_ci_or_deployment_path(path: str) -> bool:
    pure_path = PurePosixPath(path)
    parts = _path_parts(path)
    name = pure_path.name
    return bool(
        parts
        & {
            ".azure-pipelines",
            ".github",
            "deploy",
            "deployment",
            "helm",
            "infra",
            "k8s",
            "kubernetes",
            "terraform",
            "workflows",
        }
        or name.startswith("dockerfile")
        or name.startswith("docker-compose")
        or name.startswith("azure-pipelines")
    )

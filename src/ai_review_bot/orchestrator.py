from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from ai_review_bot.azure_devops import AzureDevOpsClient
from ai_review_bot.config import Settings
from ai_review_bot.events import CommandKind, HookEvent, parse_command, parse_hook
from ai_review_bot.models import JobKind, JobState, PullRequestRef, ReviewFinding, ReviewJob
from ai_review_bot.review_engine import ReviewEngine
from ai_review_bot.storage import JobStore

LOGGER = logging.getLogger(__name__)


HELP_TEXT = """可用命令：

- `/ai-review review`：深入审查当前提交
- `/ai-review recheck`：复查当前提交并关闭已修复问题
- `/ai-review ask <问题>`：结合当前 PR 和所在代码行回答问题
- `/ai-review help`：显示本帮助
"""


@dataclass(slots=True)
class BotMetrics:
    hooks_received: int = 0
    hooks_duplicate: int = 0
    hooks_ignored: int = 0
    jobs_enqueued: int = 0
    reviews_completed: int = 0
    reviews_skipped: int = 0
    questions_answered: int = 0
    jobs_failed: int = 0

    def snapshot(self) -> dict[str, int]:
        return {
            "hooks_received": self.hooks_received,
            "hooks_duplicate": self.hooks_duplicate,
            "hooks_ignored": self.hooks_ignored,
            "jobs_enqueued": self.jobs_enqueued,
            "reviews_completed": self.reviews_completed,
            "reviews_skipped": self.reviews_skipped,
            "questions_answered": self.questions_answered,
            "jobs_failed": self.jobs_failed,
        }


class ReviewBot:
    def __init__(
        self,
        settings: Settings,
        store: JobStore,
        azure_devops: AzureDevOpsClient,
        review_engine: ReviewEngine,
    ) -> None:
        self.settings = settings
        self.store = store
        self.azure_devops = azure_devops
        self.review_engine = review_engine
        self.metrics = BotMetrics()
        self._stop_event = asyncio.Event()
        self._worker_task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        if self._worker_task is not None:
            return
        self.store.initialize()
        self._stop_event.clear()
        self._worker_task = asyncio.create_task(self._worker_loop(), name="ai-review-worker")

    async def stop(self) -> None:
        self._stop_event.set()
        task = self._worker_task
        self._worker_task = None
        if task is not None:
            await task

    async def aclose(self) -> None:
        await self.stop()
        await self.review_engine.aclose()
        await self.azure_devops.aclose()
        self.store.close()

    async def handle_hook(self, payload: Mapping[str, Any]) -> str:
        event = parse_hook(payload, self.settings.ado_project)
        self.metrics.hooks_received += 1
        if not self.store.record_event(event.event_id):
            self.metrics.hooks_duplicate += 1
            return "duplicate"

        try:
            if event.comment is not None:
                if event.comment.author_id == self.settings.ado_bot_user_id:
                    self.metrics.hooks_ignored += 1
                    return "ignored-bot-comment"
                command = parse_command(event.comment.content)
                if command is None:
                    self.metrics.hooks_ignored += 1
                    return "ignored-comment"
            else:
                command = None

            pr = await self.azure_devops.get_pull_request(
                event.project,
                event.repository_id,
                event.pull_request_id,
            )

            if event.comment is not None and command is not None:
                if command.kind is CommandKind.HELP:
                    await self._reply_to_event(event, HELP_TEXT)
                    return "helped"
                kind = {
                    CommandKind.REVIEW: JobKind.REVIEW,
                    CommandKind.RECHECK: JobKind.RECHECK,
                    CommandKind.ASK: JobKind.QUESTION,
                }[command.kind]
                self.store.enqueue(
                    event.event_id,
                    kind,
                    pr,
                    _utcnow(),
                    question=command.argument,
                    thread_id=event.comment.thread_id,
                    comment_id=event.comment.comment_id,
                    metadata={
                        "manual": True,
                        "file_path": event.comment.file_path,
                        "line": event.comment.line,
                    },
                    coalesce=kind in {JobKind.REVIEW, JobKind.RECHECK},
                )
                self.metrics.jobs_enqueued += 1
                await self._reply_to_event(
                    event,
                    f"已接收，将处理当前提交 `{pr.source_commit[:8]}`。",
                    marker=f"ack:{event.event_id}",
                )
                return "queued-command"

            if pr.is_draft:
                self.metrics.hooks_ignored += 1
                self.store.upsert_pull_request(pr)
                return "ignored-draft"

            state = self.store.get_pull_request_state(pr)
            if state is not None and pr.source_commit in {
                state.last_reviewed_commit,
                state.pending_commit,
            }:
                self.metrics.hooks_ignored += 1
                return "ignored-unchanged"

            self.store.enqueue(
                event.event_id,
                JobKind.REVIEW,
                pr,
                _utcnow() + timedelta(seconds=self.settings.debounce_seconds),
                metadata={"manual": False},
                coalesce=True,
            )
            self.metrics.jobs_enqueued += 1
            return "queued-review"
        except Exception:
            self.store.forget_event(event.event_id)
            raise

    async def run_once(self) -> bool:
        job = self.store.claim_due()
        if job is None:
            return False
        try:
            completed = await self._execute_job(job)
            if completed:
                self.store.mark_succeeded(job.id)
        except Exception as exc:
            LOGGER.exception("review job %s failed", job.id)
            state = self.store.retry_or_fail(
                job.id,
                str(exc),
                max_attempts=self.settings.max_job_attempts,
                retry_delay=timedelta(seconds=30 * (2 ** max(0, job.attempts - 1))),
            )
            if state is JobState.FAILED:
                self.metrics.jobs_failed += 1
                await self._publish_terminal_error(job, str(exc))
        return True

    async def _worker_loop(self) -> None:
        while not self._stop_event.is_set():
            processed = await self.run_once()
            if processed:
                await asyncio.sleep(0)
                continue
            with suppress(TimeoutError):
                await asyncio.wait_for(
                    self._stop_event.wait(),
                    timeout=self.settings.worker_poll_seconds,
                )

    async def _execute_job(self, job: ReviewJob) -> bool:
        current = await self.azure_devops.get_pull_request(
            job.pr.project_id,
            job.pr.repository_id,
            job.pr.pull_request_id,
        )
        if current.source_commit != job.pr.source_commit:
            await self._supersede(job, current)
            return False
        if job.kind is JobKind.QUESTION:
            await self._answer_question(job, current)
            return True
        return await self._review(job, current)

    async def _review(self, job: ReviewJob, pr: PullRequestRef) -> bool:
        remote_url = self.settings.repository_url(pr.project_id, pr.repository_id)
        manual = bool(job.metadata.get("manual"))
        pr_state = self.store.get_pull_request_state(pr)
        stored_findings = self.store.list_active_findings(pr)
        existing_findings = tuple(item.finding for item in stored_findings)
        last_reviewed_commit = pr_state.last_reviewed_commit if pr_state is not None else None
        use_incremental_base = not manual or job.kind is JobKind.RECHECK
        review_base_commit = (
            last_reviewed_commit
            if use_incremental_base and last_reviewed_commit
            else pr.target_commit
        )
        if not manual and not existing_findings:
            assessment = await asyncio.to_thread(
                self.review_engine.assess,
                remote_url,
                pr.source_commit,
                pr.target_commit,
                is_draft=pr.is_draft,
                fetch_ref=pr.source_branch or None,
                review_base_commit=review_base_commit,
            )
            if not assessment.should_review:
                await self._set_status(
                    pr,
                    "notApplicable",
                    "低风险变更：" + "; ".join(assessment.reasons[:3]),
                )
                self.store.mark_reviewed(pr)
                self.metrics.reviews_skipped += 1
                return True

        await self._set_status(pr, "pending", "AI 深度审查进行中")
        result = await self.review_engine.review(
            remote_url,
            pr.source_commit,
            pr.target_commit,
            is_draft=pr.is_draft,
            fetch_ref=pr.source_branch or None,
            review_base_commit=review_base_commit,
            existing_findings=existing_findings,
        )

        latest = await self.azure_devops.get_pull_request(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
        )
        if latest.source_commit != pr.source_commit:
            await self._supersede(job, latest)
            return False

        threads = await self.azure_devops.list_threads(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
        )
        markers = _thread_markers(threads)
        change_map, iteration_id = await self._latest_change_map(pr)
        existing = {item.finding.fingerprint: item for item in stored_findings}
        inline_comments_created = 0

        for finding in result.findings:
            marker = f"finding:{finding.fingerprint}"
            stored = existing.get(finding.fingerprint)
            thread_id = stored.thread_id if stored is not None else None
            path = _normalise_path(finding.path)
            tracking_id = change_map.get(path) if path else None
            should_create_inline = (
                thread_id is None
                and marker not in markers
                and path is not None
                and finding.line is not None
                and tracking_id is not None
                and inline_comments_created < self.settings.max_inline_comments
            )
            if should_create_inline:
                response = await self.azure_devops.create_thread(
                    pr.project_id,
                    pr.repository_id,
                    pr.pull_request_id,
                    _format_finding(finding, marker),
                    path=path,
                    line=finding.line,
                    iteration_id=iteration_id,
                    change_tracking_id=tracking_id,
                )
                response_id = response.get("id")
                thread_id = response_id if isinstance(response_id, int) else None
                inline_comments_created += 1
            self.store.save_finding(pr, finding, thread_id)

        current_fingerprints = {finding.fingerprint for finding in result.findings}
        resolved_threads = self.store.resolve_findings_not_in(pr, current_fingerprints)
        for thread_id in resolved_threads:
            await self.azure_devops.update_thread_status(
                pr.project_id,
                pr.repository_id,
                pr.pull_request_id,
                thread_id,
                "fixed",
            )

        summary_marker = f"summary-job:{job.id}"
        if summary_marker not in markers:
            summary = _format_summary(result.summary, result.findings, result.inspected_paths)
            summary = f"{summary}\n\n<!-- ai-review:{summary_marker} -->"
            if job.thread_id is not None:
                await self.azure_devops.reply_to_thread(
                    pr.project_id,
                    pr.repository_id,
                    pr.pull_request_id,
                    job.thread_id,
                    summary,
                    parent_comment_id=job.comment_id or 0,
                )
            else:
                await self.azure_devops.create_thread(
                    pr.project_id,
                    pr.repository_id,
                    pr.pull_request_id,
                    summary,
                )

        await self._set_status(pr, "succeeded", f"审查完成：{len(result.findings)} 个问题")
        self.store.mark_reviewed(pr)
        self.metrics.reviews_completed += 1
        return True

    async def _answer_question(self, job: ReviewJob, pr: PullRequestRef) -> None:
        if not job.question or job.thread_id is None:
            raise ValueError("question job is missing question or thread id")
        threads = await self.azure_devops.list_threads(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
        )
        marker = f"answer-job:{job.id}"
        if marker in _thread_markers(threads):
            return
        conversation = _thread_conversation(threads, job.thread_id)
        answer = await self.review_engine.answer(
            self.settings.repository_url(pr.project_id, pr.repository_id),
            pr.source_commit,
            pr.target_commit,
            job.question,
            fetch_ref=pr.source_branch or None,
            file_path=_optional_string(job.metadata.get("file_path")),
            line=_optional_int(job.metadata.get("line")),
            conversation=conversation,
        )
        await self.azure_devops.reply_to_thread(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
            job.thread_id,
            f"{answer}\n\n<!-- ai-review:{marker} -->",
            parent_comment_id=job.comment_id or 0,
        )
        self.metrics.questions_answered += 1

    async def _supersede(self, job: ReviewJob, current: PullRequestRef) -> None:
        self.store.mark_cancelled(job.id)
        manual = bool(job.metadata.get("manual"))
        self.store.enqueue(
            f"superseded:{job.id}:{current.source_commit}",
            job.kind,
            current,
            _utcnow() if manual else _utcnow() + timedelta(seconds=self.settings.debounce_seconds),
            question=job.question,
            thread_id=job.thread_id,
            comment_id=job.comment_id,
            metadata=job.metadata,
            coalesce=job.kind in {JobKind.REVIEW, JobKind.RECHECK},
        )
        self.metrics.jobs_enqueued += 1

    async def _latest_change_map(self, pr: PullRequestRef) -> tuple[dict[str, int], int | None]:
        iterations = await self.azure_devops.list_iterations(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
        )
        iteration_ids: list[int] = []
        for item in iterations:
            iteration_id = item.get("id")
            if isinstance(iteration_id, int) and not isinstance(iteration_id, bool):
                iteration_ids.append(iteration_id)
        if not iteration_ids:
            return {}, None
        iteration_id = max(iteration_ids)
        changes = await self.azure_devops.list_iteration_changes(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
            iteration_id,
        )
        result: dict[str, int] = {}
        for change in changes:
            change_item = change.get("item")
            path = change_item.get("path") if isinstance(change_item, Mapping) else None
            tracking_id = change.get("changeTrackingId")
            if isinstance(path, str) and isinstance(tracking_id, int):
                result[_normalise_path(path) or path] = tracking_id
        return result, iteration_id

    async def _set_status(self, pr: PullRequestRef, state: str, description: str) -> None:
        await self.azure_devops.set_pull_request_status(
            pr.project_id,
            pr.repository_id,
            pr.pull_request_id,
            state,
            description[:200],
        )

    async def _reply_to_event(
        self,
        event: HookEvent,
        content: str,
        *,
        marker: str | None = None,
    ) -> None:
        if event.comment is None:
            raise ValueError("event does not contain a comment")
        if marker:
            content = f"{content}\n\n<!-- ai-review:{marker} -->"
        await self.azure_devops.reply_to_thread(
            event.project,
            event.repository_id,
            event.pull_request_id,
            event.comment.thread_id,
            content,
            parent_comment_id=event.comment.comment_id,
        )

    async def _publish_terminal_error(self, job: ReviewJob, error: str) -> None:
        try:
            await self._set_status(job.pr, "error", "AI 审查失败，请查看机器人评论")
            content = (
                "AI Review 连续重试后仍然失败。请检查服务日志或重新执行 "
                f"`/ai-review review`。\n\n错误：`{error[:500]}`"
            )
            if job.thread_id is not None:
                await self.azure_devops.reply_to_thread(
                    job.pr.project_id,
                    job.pr.repository_id,
                    job.pr.pull_request_id,
                    job.thread_id,
                    content,
                    parent_comment_id=job.comment_id or 0,
                )
            else:
                await self.azure_devops.create_thread(
                    job.pr.project_id,
                    job.pr.repository_id,
                    job.pr.pull_request_id,
                    content,
                )
        except Exception:
            LOGGER.exception("failed to publish terminal error for job %s", job.id)


def _format_finding(finding: ReviewFinding, marker: str) -> str:
    return (
        f"**[{finding.severity.upper()} · {finding.confidence:.0%}] {finding.title}**\n\n"
        f"证据：{finding.evidence}\n\n"
        f"影响：{finding.impact}\n\n"
        f"建议：{finding.suggestion}\n\n"
        f"<!-- ai-review:{marker} -->"
    )


def _format_summary(
    summary: str,
    findings: Sequence[ReviewFinding],
    inspected_paths: Sequence[str],
) -> str:
    lines = ["## AI 深度审查", "", summary.strip()]
    if findings:
        lines.extend(["", "### 发现"])
        for finding in findings:
            location = ""
            if finding.path:
                location = f" — `{finding.path}{f':{finding.line}' if finding.line else ''}`"
            lines.append(
                f"- **{finding.severity.upper()}** {finding.title}{location}"
                f"（置信度 {finding.confidence:.0%}）"
            )
    else:
        lines.extend(["", "未发现需要报告的中高风险问题。"])
    if inspected_paths:
        shown = ", ".join(f"`{path}`" for path in inspected_paths[:12])
        lines.extend(["", f"检查范围：{shown}"])
    return "\n".join(lines)[:60_000]


def _thread_markers(threads: Sequence[Mapping[str, Any]]) -> set[str]:
    markers: set[str] = set()
    for thread in threads:
        comments = thread.get("comments")
        if not isinstance(comments, list):
            continue
        for comment in comments:
            if not isinstance(comment, Mapping):
                continue
            content = comment.get("content")
            if not isinstance(content, str):
                continue
            start = 0
            prefix = "<!-- ai-review:"
            while (index := content.find(prefix, start)) >= 0:
                end = content.find(" -->", index)
                if end < 0:
                    break
                markers.add(content[index + len(prefix) : end])
                start = end + 4
    return markers


def _thread_conversation(
    threads: Sequence[Mapping[str, Any]], thread_id: int
) -> tuple[str, ...]:
    for thread in threads:
        if thread.get("id") != thread_id:
            continue
        comments = thread.get("comments")
        if not isinstance(comments, list):
            return ()
        return tuple(
            content
            for comment in comments
            if isinstance(comment, Mapping)
            and isinstance((content := comment.get("content")), str)
        )[-12:]
    return ()


def _normalise_path(path: str | None) -> str | None:
    return path.lstrip("/").replace("\\", "/") if path else None


def _optional_string(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _optional_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _utcnow() -> datetime:
    return datetime.now(UTC)

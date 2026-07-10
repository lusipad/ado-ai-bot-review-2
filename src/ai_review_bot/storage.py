from __future__ import annotations

import json
import sqlite3
import threading
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ai_review_bot.models import (
    JobKind,
    JobState,
    PullRequestRef,
    ReviewFinding,
    ReviewJob,
)


@dataclass(frozen=True, slots=True)
class PullRequestState:
    pr: PullRequestRef
    last_reviewed_commit: str | None
    pending_commit: str | None


@dataclass(frozen=True, slots=True)
class StoredFinding:
    finding: ReviewFinding
    source_commit: str
    thread_id: int | None
    state: str


class JobStore:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._connection = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()

    def initialize(self) -> None:
        with self._lock:
            self._connection.executescript(
                """
                PRAGMA journal_mode = WAL;
                PRAGMA foreign_keys = ON;

                CREATE TABLE IF NOT EXISTS received_events (
                    event_id TEXT PRIMARY KEY,
                    received_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS pull_requests (
                    project_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    pull_request_id INTEGER NOT NULL,
                    source_commit TEXT NOT NULL,
                    target_commit TEXT NOT NULL,
                    source_branch TEXT NOT NULL,
                    target_branch TEXT NOT NULL,
                    is_draft INTEGER NOT NULL,
                    last_reviewed_commit TEXT,
                    pending_commit TEXT,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, repository_id, pull_request_id)
                );

                CREATE TABLE IF NOT EXISTS jobs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    pull_request_id INTEGER NOT NULL,
                    source_commit TEXT NOT NULL,
                    target_commit TEXT NOT NULL,
                    source_branch TEXT NOT NULL,
                    target_branch TEXT NOT NULL,
                    is_draft INTEGER NOT NULL,
                    run_after TEXT NOT NULL,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    question TEXT,
                    thread_id INTEGER,
                    comment_id INTEGER,
                    metadata_json TEXT NOT NULL DEFAULT '{}',
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_jobs_due
                    ON jobs (state, run_after, id);
                CREATE INDEX IF NOT EXISTS idx_jobs_pr
                    ON jobs (project_id, repository_id, pull_request_id, state);

                CREATE TABLE IF NOT EXISTS findings (
                    project_id TEXT NOT NULL,
                    repository_id TEXT NOT NULL,
                    pull_request_id INTEGER NOT NULL,
                    fingerprint TEXT NOT NULL,
                    source_commit TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    title TEXT NOT NULL,
                    evidence TEXT NOT NULL,
                    impact TEXT NOT NULL,
                    suggestion TEXT NOT NULL,
                    path TEXT,
                    line INTEGER,
                    thread_id INTEGER,
                    state TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY (project_id, repository_id, pull_request_id, fingerprint)
                );
                """
            )
            self.recover_running_jobs()

    def close(self) -> None:
        with self._lock:
            self._connection.close()

    def record_event(self, event_id: str) -> bool:
        with self._lock:
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO received_events(event_id, received_at) VALUES (?, ?)",
                (event_id, _format_datetime(_utcnow())),
            )
            return cursor.rowcount == 1

    def forget_event(self, event_id: str) -> None:
        with self._lock:
            self._connection.execute(
                "DELETE FROM received_events WHERE event_id = ?", (event_id,)
            )

    def upsert_pull_request(self, pr: PullRequestRef, pending_commit: str | None = None) -> None:
        now = _format_datetime(_utcnow())
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO pull_requests (
                    project_id, repository_id, pull_request_id,
                    source_commit, target_commit, source_branch, target_branch,
                    is_draft, pending_commit, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project_id, repository_id, pull_request_id) DO UPDATE SET
                    source_commit = excluded.source_commit,
                    target_commit = excluded.target_commit,
                    source_branch = excluded.source_branch,
                    target_branch = excluded.target_branch,
                    is_draft = excluded.is_draft,
                    pending_commit = COALESCE(
                        excluded.pending_commit,
                        pull_requests.pending_commit
                    ),
                    updated_at = excluded.updated_at
                """,
                (
                    pr.project_id,
                    pr.repository_id,
                    pr.pull_request_id,
                    pr.source_commit,
                    pr.target_commit,
                    pr.source_branch,
                    pr.target_branch,
                    int(pr.is_draft),
                    pending_commit,
                    now,
                ),
            )

    def get_pull_request_state(self, pr: PullRequestRef) -> PullRequestState | None:
        with self._lock:
            row = self._connection.execute(
                """
                SELECT * FROM pull_requests
                WHERE project_id = ? AND repository_id = ? AND pull_request_id = ?
                """,
                (pr.project_id, pr.repository_id, pr.pull_request_id),
            ).fetchone()
        return _row_to_pr_state(row) if row is not None else None

    def enqueue(
        self,
        event_id: str,
        kind: JobKind,
        pr: PullRequestRef,
        run_after: datetime,
        *,
        question: str | None = None,
        thread_id: int | None = None,
        comment_id: int | None = None,
        metadata: dict[str, Any] | None = None,
        coalesce: bool = False,
    ) -> int:
        now = _format_datetime(_utcnow())
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                if coalesce:
                    self._connection.execute(
                        """
                        UPDATE jobs SET state = ?, updated_at = ?
                        WHERE project_id = ? AND repository_id = ? AND pull_request_id = ?
                          AND state = ? AND kind IN (?, ?)
                        """,
                        (
                            JobState.CANCELLED,
                            now,
                            pr.project_id,
                            pr.repository_id,
                            pr.pull_request_id,
                            JobState.PENDING,
                            JobKind.REVIEW,
                            JobKind.RECHECK,
                        ),
                    )
                cursor = self._connection.execute(
                    """
                    INSERT INTO jobs (
                        event_id, kind, project_id, repository_id, pull_request_id,
                        source_commit, target_commit, source_branch, target_branch,
                        is_draft, run_after, state, question, thread_id, comment_id,
                        metadata_json, created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        event_id,
                        kind,
                        pr.project_id,
                        pr.repository_id,
                        pr.pull_request_id,
                        pr.source_commit,
                        pr.target_commit,
                        pr.source_branch,
                        pr.target_branch,
                        int(pr.is_draft),
                        _format_datetime(run_after),
                        JobState.PENDING,
                        question,
                        thread_id,
                        comment_id,
                        json.dumps(metadata or {}, ensure_ascii=False),
                        now,
                        now,
                    ),
                )
                self.upsert_pull_request(pr, pending_commit=pr.source_commit)
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
            job_id = cursor.lastrowid
            if job_id is None:
                raise RuntimeError("SQLite did not return an id for the inserted job")
            return job_id

    def claim_due(self, now: datetime | None = None) -> ReviewJob | None:
        due = _format_datetime(now or _utcnow())
        with self._lock:
            self._connection.execute("BEGIN IMMEDIATE")
            try:
                row = self._connection.execute(
                    """
                    SELECT * FROM jobs
                    WHERE state = ? AND run_after <= ?
                    ORDER BY run_after, id
                    LIMIT 1
                    """,
                    (JobState.PENDING, due),
                ).fetchone()
                if row is None:
                    self._connection.execute("COMMIT")
                    return None
                attempts = int(row["attempts"]) + 1
                self._connection.execute(
                    "UPDATE jobs SET state = ?, attempts = ?, updated_at = ? WHERE id = ?",
                    (JobState.RUNNING, attempts, due, row["id"]),
                )
                self._connection.execute("COMMIT")
            except Exception:
                self._connection.execute("ROLLBACK")
                raise
        values = dict(row)
        values["attempts"] = attempts
        values["state"] = JobState.RUNNING
        return _row_to_job(values)

    def mark_succeeded(self, job_id: int) -> None:
        self._set_job_state(job_id, JobState.SUCCEEDED)

    def mark_cancelled(self, job_id: int) -> None:
        self._set_job_state(job_id, JobState.CANCELLED)

    def retry_or_fail(
        self,
        job_id: int,
        error: str,
        *,
        max_attempts: int,
        retry_delay: timedelta = timedelta(seconds=30),
    ) -> JobState:
        with self._lock:
            row = self._connection.execute(
                "SELECT attempts FROM jobs WHERE id = ?", (job_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"job does not exist: {job_id}")
            attempts = int(row["attempts"])
            if attempts >= max_attempts:
                state = JobState.FAILED
                run_after = _utcnow()
            else:
                state = JobState.PENDING
                run_after = _utcnow() + retry_delay
            self._connection.execute(
                """
                UPDATE jobs
                SET state = ?, run_after = ?, last_error = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    state,
                    _format_datetime(run_after),
                    error[:4000],
                    _format_datetime(_utcnow()),
                    job_id,
                ),
            )
            return state

    def recover_running_jobs(self) -> None:
        with self._lock:
            now = _format_datetime(_utcnow())
            self._connection.execute(
                """
                UPDATE jobs SET state = ?, run_after = ?, updated_at = ?
                WHERE state = ?
                """,
                (JobState.PENDING, now, now, JobState.RUNNING),
            )

    def mark_reviewed(self, pr: PullRequestRef) -> None:
        with self._lock:
            self._connection.execute(
                """
                UPDATE pull_requests
                SET last_reviewed_commit = ?, pending_commit = NULL, updated_at = ?
                WHERE project_id = ? AND repository_id = ? AND pull_request_id = ?
                """,
                (
                    pr.source_commit,
                    _format_datetime(_utcnow()),
                    pr.project_id,
                    pr.repository_id,
                    pr.pull_request_id,
                ),
            )

    def save_finding(
        self,
        pr: PullRequestRef,
        finding: ReviewFinding,
        thread_id: int | None,
    ) -> None:
        with self._lock:
            self._connection.execute(
                """
                INSERT INTO findings (
                    project_id, repository_id, pull_request_id, fingerprint,
                    source_commit, severity, confidence, title, evidence, impact,
                    suggestion, path, line, thread_id, state, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?)
                ON CONFLICT(project_id, repository_id, pull_request_id, fingerprint)
                DO UPDATE SET
                    source_commit = excluded.source_commit,
                    severity = excluded.severity,
                    confidence = excluded.confidence,
                    title = excluded.title,
                    evidence = excluded.evidence,
                    impact = excluded.impact,
                    suggestion = excluded.suggestion,
                    path = excluded.path,
                    line = excluded.line,
                    thread_id = COALESCE(findings.thread_id, excluded.thread_id),
                    state = 'active',
                    updated_at = excluded.updated_at
                """,
                (
                    pr.project_id,
                    pr.repository_id,
                    pr.pull_request_id,
                    finding.fingerprint,
                    pr.source_commit,
                    finding.severity,
                    finding.confidence,
                    finding.title,
                    finding.evidence,
                    finding.impact,
                    finding.suggestion,
                    finding.path,
                    finding.line,
                    thread_id,
                    _format_datetime(_utcnow()),
                ),
            )

    def list_active_findings(self, pr: PullRequestRef) -> tuple[StoredFinding, ...]:
        with self._lock:
            rows = self._connection.execute(
                """
                SELECT * FROM findings
                WHERE project_id = ? AND repository_id = ? AND pull_request_id = ?
                  AND state = 'active'
                ORDER BY severity, path, line
                """,
                (pr.project_id, pr.repository_id, pr.pull_request_id),
            ).fetchall()
        return tuple(_row_to_finding(row) for row in rows)

    def resolve_findings_not_in(
        self,
        pr: PullRequestRef,
        fingerprints: set[str],
    ) -> tuple[int, ...]:
        active = self.list_active_findings(pr)
        resolved = [item for item in active if item.finding.fingerprint not in fingerprints]
        if not resolved:
            return ()
        with self._lock:
            self._connection.executemany(
                """
                UPDATE findings SET state = 'fixed', updated_at = ?
                WHERE project_id = ? AND repository_id = ? AND pull_request_id = ?
                  AND fingerprint = ?
                """,
                [
                    (
                        _format_datetime(_utcnow()),
                        pr.project_id,
                        pr.repository_id,
                        pr.pull_request_id,
                        item.finding.fingerprint,
                    )
                    for item in resolved
                ],
            )
        return tuple(item.thread_id for item in resolved if item.thread_id is not None)

    def _set_job_state(self, job_id: int, state: JobState) -> None:
        with self._lock:
            self._connection.execute(
                "UPDATE jobs SET state = ?, updated_at = ? WHERE id = ?",
                (state, _format_datetime(_utcnow()), job_id),
            )


def _row_to_pr_state(row: sqlite3.Row) -> PullRequestState:
    pr = PullRequestRef(
        project_id=str(row["project_id"]),
        repository_id=str(row["repository_id"]),
        pull_request_id=int(row["pull_request_id"]),
        source_commit=str(row["source_commit"]),
        target_commit=str(row["target_commit"]),
        source_branch=str(row["source_branch"]),
        target_branch=str(row["target_branch"]),
        is_draft=bool(row["is_draft"]),
    )
    return PullRequestState(pr, row["last_reviewed_commit"], row["pending_commit"])


def _row_to_job(row: sqlite3.Row | dict[str, Any]) -> ReviewJob:
    get = row.__getitem__
    pr = PullRequestRef(
        project_id=str(get("project_id")),
        repository_id=str(get("repository_id")),
        pull_request_id=int(get("pull_request_id")),
        source_commit=str(get("source_commit")),
        target_commit=str(get("target_commit")),
        source_branch=str(get("source_branch")),
        target_branch=str(get("target_branch")),
        is_draft=bool(get("is_draft")),
    )
    metadata = json.loads(str(get("metadata_json")))
    if not isinstance(metadata, dict):
        metadata = {}
    return ReviewJob(
        id=int(get("id")),
        event_id=str(get("event_id")),
        kind=JobKind(str(get("kind"))),
        pr=pr,
        run_after=_parse_datetime(str(get("run_after"))),
        state=JobState(str(get("state"))),
        attempts=int(get("attempts")),
        question=get("question"),
        thread_id=get("thread_id"),
        comment_id=get("comment_id"),
        metadata=metadata,
    )


def _row_to_finding(row: sqlite3.Row) -> StoredFinding:
    from ai_review_bot.models import Severity

    finding = ReviewFinding(
        severity=Severity(str(row["severity"])),
        confidence=float(row["confidence"]),
        title=str(row["title"]),
        evidence=str(row["evidence"]),
        impact=str(row["impact"]),
        suggestion=str(row["suggestion"]),
        fingerprint=str(row["fingerprint"]),
        path=row["path"],
        line=row["line"],
    )
    return StoredFinding(finding, str(row["source_commit"]), row["thread_id"], str(row["state"]))


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _format_datetime(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat()


def _parse_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)

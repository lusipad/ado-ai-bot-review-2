from datetime import UTC, datetime, timedelta

from ai_review_bot.models import JobKind, JobState, PullRequestRef, ReviewFinding, Severity
from ai_review_bot.storage import JobStore


def make_pr(commit: str = "a" * 40) -> PullRequestRef:
    return PullRequestRef(
        project_id="project",
        repository_id="repository",
        pull_request_id=7,
        source_commit=commit,
        target_commit="b" * 40,
        source_branch="refs/heads/feature",
        target_branch="refs/heads/main",
    )


def test_store_deduplicates_events_and_coalesces_review_jobs(tmp_path) -> None:
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    try:
        assert store.record_event("event-1") is True
        assert store.record_event("event-1") is False
        now = datetime.now(UTC)
        first = store.enqueue("event-1", JobKind.REVIEW, make_pr(), now, coalesce=True)
        second_pr = make_pr("c" * 40)
        second = store.enqueue("event-2", JobKind.REVIEW, second_pr, now, coalesce=True)

        job = store.claim_due(now + timedelta(seconds=1))
        assert job is not None
        assert job.id == second
        assert job.id != first
        assert job.pr.source_commit == "c" * 40
        assert job.state is JobState.RUNNING
        assert job.attempts == 1
    finally:
        store.close()

def test_store_retries_and_tracks_findings(tmp_path) -> None:
    store = JobStore(tmp_path / "queue.sqlite3")
    store.initialize()
    pr = make_pr()
    try:
        job_id = store.enqueue("event-1", JobKind.REVIEW, pr, datetime.now(UTC))
        assert store.claim_due() is not None
        assert store.retry_or_fail(job_id, "temporary", max_attempts=2) is JobState.PENDING

        finding = ReviewFinding(
            severity=Severity.HIGH,
            confidence=0.95,
            title="Race condition",
            evidence="Shared state is updated without a lock.",
            impact="Concurrent requests can lose updates.",
            suggestion="Protect the update with the existing lock.",
            fingerprint="race:src/app.py:12",
            path="/src/app.py",
            line=12,
        )
        store.save_finding(pr, finding, thread_id=99)
        assert store.list_active_findings(pr)[0].thread_id == 99
        assert store.resolve_findings_not_in(pr, set()) == (99,)
        assert store.list_active_findings(pr) == ()
    finally:
        store.close()

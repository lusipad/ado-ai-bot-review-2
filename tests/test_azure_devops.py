from __future__ import annotations

import base64
import json

import httpx
import pytest

import ai_review_bot.azure_devops as azure_devops_module
from ai_review_bot.azure_devops import (
    AzureDevOpsClient,
    AzureDevOpsHTTPError,
    AzureDevOpsRequestError,
    AzureDevOpsResponseError,
)
from ai_review_bot.models import PullRequestRef


def client_for(handler: httpx.AsyncBaseTransport) -> AzureDevOpsClient:
    return AzureDevOpsClient(
        "https://ado.example/tfs/",
        "Default Collection",
        "secret-pat",
        transport=handler,
    )


class FakeWindowsResponse:
    status_code = 200

    def __init__(self, payload: dict[str, object]) -> None:
        self.text = json.dumps(payload)


class FakeWindowsSession:
    auth: object = object()

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str | int]]] = []
        self.closed = False

    def request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, str | int],
        json: dict[str, object] | None,
        headers: dict[str, str] | None,
        timeout: float,
    ) -> FakeWindowsResponse:
        del json, headers, timeout
        self.requests.append((method, url, params))
        return FakeWindowsResponse(
            {
                "pullRequestId": 42,
                "repository": {"id": "repo", "project": {"id": "project"}},
                "lastMergeSourceCommit": {"commitId": "source"},
                "lastMergeTargetCommit": {"commitId": "target"},
                "sourceRefName": "refs/heads/feature",
                "targetRefName": "refs/heads/main",
            }
        )

    def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_windows_auth_uses_process_identity_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = FakeWindowsSession()
    monkeypatch.setattr(azure_devops_module, "_is_windows", lambda: True)
    monkeypatch.setattr(
        azure_devops_module,
        "_create_windows_session",
        lambda: (session, RuntimeError),
    )

    client = AzureDevOpsClient(
        "http://ado.example",
        "DefaultCollection",
        None,
        auth_mode="windows",
    )
    try:
        pr = await client.get_pull_request("project", "repo", 42)
    finally:
        await client.aclose()

    assert pr.source_commit == "source"
    assert session.requests[0][0] == "GET"
    assert session.requests[0][2]["api-version"] == "7.0"
    assert session.closed is True


@pytest.mark.asyncio
async def test_get_pull_request_uses_server_url_basic_auth_and_maps_ref() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.raw_path == (
            b"/tfs/Default%20Collection/My%20Project/_apis/git/repositories/Repo%20One/"
            b"pullRequests/42?api-version=7.0"
        )
        expected_auth = base64.b64encode(b":secret-pat").decode()
        assert request.headers["Authorization"] == f"Basic {expected_auth}"
        return httpx.Response(
            200,
            json={
                "pullRequestId": 42,
                "repository": {
                    "id": "repository-guid",
                    "project": {"id": "project-guid"},
                },
                "lastMergeSourceCommit": {"commitId": "source-sha"},
                "lastMergeTargetCommit": {"commitId": "target-sha"},
                "sourceRefName": "refs/heads/feature",
                "targetRefName": "refs/heads/main",
                "isDraft": True,
            },
        )

    async with client_for(httpx.MockTransport(handler)) as client:
        result = await client.get_pull_request("My Project", "Repo One", 42)

    assert result == PullRequestRef(
        project_id="project-guid",
        repository_id="repository-guid",
        pull_request_id=42,
        source_commit="source-sha",
        target_commit="target-sha",
        source_branch="refs/heads/feature",
        target_branch="refs/heads/main",
        is_draft=True,
    )


@pytest.mark.asyncio
async def test_lists_iterations_and_iteration_changes() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/iterations"):
            return httpx.Response(200, json={"value": [{"id": 1}, {"id": 2}]})
        assert request.url.path.endswith("/iterations/2/changes")
        assert request.url.params["$compareTo"] == "1"
        return httpx.Response(
            200,
            json={"changeEntries": [{"changeType": "edit", "item": {"path": "/app.py"}}]},
        )

    async with client_for(httpx.MockTransport(handler)) as client:
        iterations = await client.list_iterations("Project", "Repo", 42)
        changes = await client.list_iteration_changes(
            "Project",
            "Repo",
            42,
            2,
            compare_to=1,
        )

    assert iterations == [{"id": 1}, {"id": 2}]
    assert changes == [{"changeType": "edit", "item": {"path": "/app.py"}}]


@pytest.mark.asyncio
async def test_reads_file_at_exact_commit() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/Project/_apis/git/repositories/Repo/items")
        assert request.url.params["path"] == "/src/app.py"
        assert request.url.params["versionDescriptor.version"] == "abc123"
        assert request.url.params["versionDescriptor.versionType"] == "commit"
        assert request.url.params["includeContent"] == "true"
        assert request.url.params["$format"] == "text"
        assert request.headers["Accept"] == "text/plain"
        return httpx.Response(200, text="print('hello')\n")

    async with client_for(httpx.MockTransport(handler)) as client:
        content = await client.get_file_content("Project", "Repo", "src/app.py", "abc123")

    assert content == "print('hello')\n"


@pytest.mark.asyncio
async def test_lists_and_creates_threads_replies_and_posts_status() -> None:
    requests: list[tuple[str, str, dict[str, object] | None]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, body))
        if request.method == "GET":
            return httpx.Response(200, json={"value": [{"id": 7}]})
        return httpx.Response(200, json={"id": len(requests)})

    async with client_for(httpx.MockTransport(handler)) as client:
        threads = await client.list_threads("Project", "Repo", 42)
        await client.create_thread("Project", "Repo", 42, "Summary")
        await client.create_thread(
            "Project",
            "Repo",
            42,
            "Inline issue",
            path="src/app.py",
            line=17,
            iteration_id=3,
            change_tracking_id=11,
        )
        await client.reply_to_thread(
            "Project",
            "Repo",
            42,
            7,
            "Follow-up",
            parent_comment_id=3,
        )
        await client.update_thread_status("Project", "Repo", 42, 7, "fixed")
        await client.set_pull_request_status(
            "Project",
            "Repo",
            42,
            "succeeded",
            "Review complete",
            target_url="https://review.example/jobs/1",
        )

    assert threads == [{"id": 7}]
    assert requests[1][2] == {
        "comments": [{"parentCommentId": 0, "content": "Summary", "commentType": 1}],
        "status": 1,
    }
    assert requests[2][2] == {
        "comments": [{"parentCommentId": 0, "content": "Inline issue", "commentType": 1}],
        "status": 1,
        "threadContext": {
            "filePath": "/src/app.py",
            "rightFileStart": {"line": 17, "offset": 1},
            "rightFileEnd": {"line": 17, "offset": 1},
        },
        "pullRequestThreadContext": {
            "changeTrackingId": 11,
            "iterationContext": {
                "firstComparingIteration": 2,
                "secondComparingIteration": 3,
            },
        },
    }
    assert requests[3][1].endswith("/threads/7/comments")
    assert requests[3][2] == {
        "parentCommentId": 3,
        "content": "Follow-up",
        "commentType": 1,
    }
    assert requests[4][1].endswith("/threads/7")
    assert requests[4][2] == {"status": "fixed"}
    assert requests[5][1].endswith("/statuses")
    assert requests[5][2] == {
        "state": "succeeded",
        "description": "Review complete",
        "context": {"name": "deep", "genre": "ai-review"},
        "targetUrl": "https://review.example/jobs/1",
    }


@pytest.mark.asyncio
async def test_first_iteration_never_posts_zero_comparison_iteration() -> None:
    captured: dict[str, object] = {}

    async def handler(request: httpx.Request) -> httpx.Response:
        captured.update(json.loads(request.content))
        return httpx.Response(200, json={"id": 1})

    async with client_for(httpx.MockTransport(handler)) as client:
        await client.create_thread(
            "Project",
            "Repo",
            42,
            "Inline issue",
            path="src/app.py",
            line=3,
            iteration_id=1,
            change_tracking_id=1,
        )

    context = captured["pullRequestThreadContext"]
    assert context["iterationContext"] == {  # type: ignore[index]
        "firstComparingIteration": 1,
        "secondComparingIteration": 1,
    }


@pytest.mark.asyncio
async def test_raises_clear_error_for_http_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, text="permission denied")

    async with client_for(httpx.MockTransport(handler)) as client:
        with pytest.raises(AzureDevOpsHTTPError) as error:
            await client.list_threads("Project", "Repo", 42)

    assert error.value.status_code == 403
    assert error.value.method == "GET"
    assert "permission denied" in str(error.value)


@pytest.mark.asyncio
async def test_raises_clear_error_for_unexpected_payload() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"value": ["not-an-object"]})

    async with client_for(httpx.MockTransport(handler)) as client:
        with pytest.raises(AzureDevOpsResponseError, match="list of objects"):
            await client.list_threads("Project", "Repo", 42)


@pytest.mark.asyncio
async def test_raises_clear_error_for_transport_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    async with client_for(httpx.MockTransport(handler)) as client:
        with pytest.raises(AzureDevOpsRequestError, match="connection refused"):
            await client.list_threads("Project", "Repo", 42)


def test_inline_thread_requires_path_and_line_together() -> None:
    client = client_for(httpx.MockTransport(lambda request: httpx.Response(200)))

    async def create_invalid_thread() -> None:
        try:
            await client.create_thread("Project", "Repo", 42, "Issue", path="app.py")
        finally:
            await client.aclose()

    with pytest.raises(ValueError, match="provided together"):
        import asyncio

        asyncio.run(create_invalid_thread())

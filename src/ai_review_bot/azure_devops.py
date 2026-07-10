from __future__ import annotations

import asyncio
import importlib
import json
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal, Protocol, cast
from urllib.parse import quote

import httpx

from ai_review_bot.models import PullRequestRef

JsonObject = dict[str, Any]
AuthMode = Literal["pat", "windows"]


def _is_windows() -> bool:
    return os.name == "nt"


class _SyncResponse(Protocol):
    status_code: int
    text: str


class _SyncSession(Protocol):
    auth: object

    def request(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int],
        json: JsonObject | None,
        headers: Mapping[str, str] | None,
        timeout: float,
    ) -> _SyncResponse: ...

    def close(self) -> None: ...


@dataclass(frozen=True)
class _Response:
    status_code: int
    method: str
    url: str
    text: str

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def json(self) -> object:
        return json.loads(self.text)


def _create_windows_session() -> tuple[_SyncSession, type[Exception]]:
    try:
        requests_module = importlib.import_module("requests")
        negotiate_module = importlib.import_module("requests_negotiate_sspi")
    except ImportError as exc:
        raise RuntimeError(
            "Windows authentication requires the optional dependencies; "
            "install azure-devops-ai-review-bot[windows-auth]"
        ) from exc

    session_factory = cast(Callable[[], _SyncSession], requests_module.Session)
    auth_factory = cast(Callable[[], object], negotiate_module.HttpNegotiateAuth)
    request_error = cast(type[Exception], requests_module.exceptions.RequestException)

    session = session_factory()
    session.auth = auth_factory()
    return session, request_error


def _redact(value: str, secret: str | None) -> str:
    if secret:
        return value.replace(secret, "[REDACTED]")
    return value


class AzureDevOpsError(Exception):
    """Base error raised by the Azure DevOps REST client."""


class AzureDevOpsRequestError(AzureDevOpsError):
    """Raised when a request cannot reach Azure DevOps."""

    def __init__(self, method: str, url: str, detail: str) -> None:
        self.method = method
        self.url = url
        self.detail = detail
        super().__init__(f"Azure DevOps request failed: {method} {url}: {detail}")


class AzureDevOpsHTTPError(AzureDevOpsError):
    """Raised when Azure DevOps returns a non-success HTTP status."""

    def __init__(self, response: _Response, *, secret: str | None = None) -> None:
        self.status_code = response.status_code
        self.method = response.method
        self.url = _redact(response.url, secret)
        self.response_text = _redact(response.text, secret)
        detail = self.response_text.strip()[:500] or "empty response body"
        super().__init__(
            f"Azure DevOps returned HTTP {self.status_code} for "
            f"{self.method} {self.url}: {detail}"
        )


class AzureDevOpsResponseError(AzureDevOpsError):
    """Raised when a successful response has an unexpected payload."""


class AzureDevOpsClient:
    """Minimal asynchronous client for Azure DevOps Server 2022 Git APIs."""

    API_VERSION = "7.0"

    def __init__(
        self,
        instance_url: str,
        collection: str,
        pat: str | None,
        *,
        auth_mode: AuthMode = "pat",
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not instance_url.strip():
            raise ValueError("instance_url must not be empty")
        if not collection.strip(" /"):
            raise ValueError("collection must not be empty")
        if auth_mode not in {"pat", "windows"}:
            raise ValueError(f"unsupported Azure DevOps auth mode: {auth_mode}")
        if auth_mode == "pat" and not pat:
            raise ValueError("pat must not be empty when auth_mode is 'pat'")
        if auth_mode == "windows" and not _is_windows():
            raise ValueError("auth_mode 'windows' is only supported on Windows")
        if auth_mode == "windows" and transport is not None:
            raise ValueError("transport is only supported when auth_mode is 'pat'")

        collection_segment = quote(collection.strip(" /"), safe="")
        self._base_url = f"{instance_url.rstrip('/')}/{collection_segment}"
        self._timeout = timeout
        self._secret = pat
        self._client: httpx.AsyncClient | None = None
        self._windows_session: _SyncSession | None = None
        self._windows_request_error: type[Exception] | None = None

        if auth_mode == "pat":
            assert pat is not None
            self._client = httpx.AsyncClient(
                auth=httpx.BasicAuth("", pat),
                timeout=timeout,
                transport=transport,
            )
        else:
            self._windows_session, self._windows_request_error = _create_windows_session()

    async def __aenter__(self) -> AzureDevOpsClient:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
        if self._windows_session is not None:
            await asyncio.to_thread(self._windows_session.close)

    async def get_pull_request(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
    ) -> PullRequestRef:
        payload = await self._request_json(
            "GET",
            self._pull_request_path(project, repository, pull_request_id),
        )
        repository_payload = self._object_field(payload, "repository")
        project_payload = repository_payload.get("project")

        project_id = project
        if isinstance(project_payload, dict) and isinstance(project_payload.get("id"), str):
            project_id = project_payload["id"]

        repository_id = repository
        if isinstance(repository_payload.get("id"), str):
            repository_id = repository_payload["id"]

        return PullRequestRef(
            project_id=project_id,
            repository_id=repository_id,
            pull_request_id=self._int_field(payload, "pullRequestId", pull_request_id),
            source_commit=self._nested_string(payload, "lastMergeSourceCommit", "commitId"),
            target_commit=self._nested_string(payload, "lastMergeTargetCommit", "commitId"),
            source_branch=self._optional_string(payload, "sourceRefName"),
            target_branch=self._optional_string(payload, "targetRefName"),
            is_draft=payload.get("isDraft") is True,
        )

    async def list_iterations(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
    ) -> list[JsonObject]:
        payload = await self._request_json(
            "GET",
            f"{self._pull_request_path(project, repository, pull_request_id)}/iterations",
        )
        return self._object_list(payload, "value")

    async def list_iteration_changes(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
        iteration_id: int,
        *,
        compare_to: int | None = None,
    ) -> list[JsonObject]:
        params: dict[str, str | int] = {}
        if compare_to is not None:
            params["$compareTo"] = compare_to
        payload = await self._request_json(
            "GET",
            (
                f"{self._pull_request_path(project, repository, pull_request_id)}"
                f"/iterations/{iteration_id}/changes"
            ),
            params=params,
        )
        return self._object_list(payload, "changeEntries")

    async def get_file_content(
        self,
        project: str,
        repository: str,
        path: str,
        commit: str,
    ) -> str:
        if not path.strip(" /"):
            raise ValueError("path must not be empty")
        if not commit:
            raise ValueError("commit must not be empty")

        normalized_path = "/" + path.lstrip("/")
        response = await self._request(
            "GET",
            f"{self._repository_path(project, repository)}/items",
            params={
                "path": normalized_path,
                "versionDescriptor.version": commit,
                "versionDescriptor.versionType": "commit",
                "includeContent": "true",
                "$format": "text",
            },
            headers={"Accept": "text/plain"},
        )
        return response.text

    async def list_threads(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
    ) -> list[JsonObject]:
        payload = await self._request_json(
            "GET",
            f"{self._pull_request_path(project, repository, pull_request_id)}/threads",
        )
        return self._object_list(payload, "value")

    async def create_thread(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
        content: str,
        *,
        path: str | None = None,
        line: int | None = None,
        iteration_id: int | None = None,
        change_tracking_id: int | None = None,
    ) -> JsonObject:
        if (path is None) != (line is None):
            raise ValueError("path and line must be provided together for an inline thread")
        if line is not None and line < 1:
            raise ValueError("line must be at least 1")

        body: JsonObject = {
            "comments": [
                {
                    "parentCommentId": 0,
                    "content": content,
                    "commentType": 1,
                }
            ],
            "status": 1,
        }
        if path is not None and line is not None:
            position = {"line": line, "offset": 1}
            body["threadContext"] = {
                "filePath": "/" + path.lstrip("/"),
                "rightFileStart": position,
                "rightFileEnd": position,
            }
            if (iteration_id is None) != (change_tracking_id is None):
                raise ValueError(
                    "iteration_id and change_tracking_id must be provided together"
                )
            if iteration_id is not None and change_tracking_id is not None:
                body["pullRequestThreadContext"] = {
                    "changeTrackingId": change_tracking_id,
                    "iterationContext": {
                        "firstComparingIteration": max(1, iteration_id - 1),
                        "secondComparingIteration": iteration_id,
                    },
                }

        return await self._request_json(
            "POST",
            f"{self._pull_request_path(project, repository, pull_request_id)}/threads",
            json_body=body,
        )

    async def reply_to_thread(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
        thread_id: int,
        content: str,
        *,
        parent_comment_id: int = 0,
    ) -> JsonObject:
        return await self._request_json(
            "POST",
            (
                f"{self._pull_request_path(project, repository, pull_request_id)}"
                f"/threads/{thread_id}/comments"
            ),
            json_body={
                "parentCommentId": parent_comment_id,
                "content": content,
                "commentType": 1,
            },
        )

    async def update_thread_status(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
        thread_id: int,
        status: str,
    ) -> JsonObject:
        allowed_statuses = {"active", "fixed", "wontFix", "closed", "byDesign", "pending"}
        if status not in allowed_statuses:
            raise ValueError(f"unsupported thread status: {status}")
        return await self._request_json(
            "PATCH",
            (
                f"{self._pull_request_path(project, repository, pull_request_id)}"
                f"/threads/{thread_id}"
            ),
            json_body={"status": status},
        )

    async def set_pull_request_status(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
        state: str,
        description: str,
        *,
        context_name: str = "deep",
        context_genre: str = "ai-review",
        target_url: str | None = None,
    ) -> JsonObject:
        body: JsonObject = {
            "state": state,
            "description": description,
            "context": {"name": context_name, "genre": context_genre},
        }
        if target_url is not None:
            body["targetUrl"] = target_url

        return await self._request_json(
            "POST",
            f"{self._pull_request_path(project, repository, pull_request_id)}/statuses",
            json_body=body,
        )

    def _repository_path(self, project: str, repository: str) -> str:
        project_segment = self._segment(project, "project")
        repository_segment = self._segment(repository, "repository")
        return f"{project_segment}/_apis/git/repositories/{repository_segment}"

    def _pull_request_path(
        self,
        project: str,
        repository: str,
        pull_request_id: int,
    ) -> str:
        return f"{self._repository_path(project, repository)}/pullRequests/{pull_request_id}"

    @staticmethod
    def _segment(value: str, name: str) -> str:
        if not value.strip(" /"):
            raise ValueError(f"{name} must not be empty")
        return quote(value.strip(" /"), safe="")

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: JsonObject | None = None,
    ) -> JsonObject:
        response = await self._request(method, path, params=params, json_body=json_body)
        try:
            payload = response.json()
        except ValueError as exc:
            raise AzureDevOpsResponseError(
                f"Azure DevOps returned invalid JSON for {method} {response.url}"
            ) from exc
        if not isinstance(payload, dict):
            raise AzureDevOpsResponseError(
                f"Azure DevOps returned a non-object JSON payload for "
                f"{method} {response.url}"
            )
        return payload

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str | int] | None = None,
        json_body: JsonObject | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> _Response:
        request_params = dict(params or {})
        request_params["api-version"] = self.API_VERSION
        url = f"{self._base_url}/{path}"
        if self._client is not None:
            try:
                httpx_response = await self._client.request(
                    method,
                    url,
                    params=request_params,
                    json=json_body,
                    headers=headers,
                )
            except httpx.RequestError as exc:
                detail = _redact(str(exc), self._secret)
                raise AzureDevOpsRequestError(method, url, detail) from None
            response = _Response(
                status_code=httpx_response.status_code,
                method=httpx_response.request.method,
                url=str(httpx_response.request.url),
                text=httpx_response.text,
            )
        else:
            response = await asyncio.to_thread(
                self._request_with_windows_auth,
                method,
                url,
                request_params,
                json_body,
                headers,
            )

        if not response.is_success:
            raise AzureDevOpsHTTPError(response, secret=self._secret)
        return response

    def _request_with_windows_auth(
        self,
        method: str,
        url: str,
        params: Mapping[str, str | int],
        json_body: JsonObject | None,
        headers: Mapping[str, str] | None,
    ) -> _Response:
        session = self._windows_session
        request_error = self._windows_request_error
        if session is None or request_error is None:
            raise RuntimeError("Windows authentication session is not initialized")
        try:
            sync_response = session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                timeout=self._timeout,
            )
        except request_error as exc:
            detail = _redact(str(exc), self._secret)
            raise AzureDevOpsRequestError(method, url, detail) from None
        return _Response(
            status_code=sync_response.status_code,
            method=method,
            url=url,
            text=sync_response.text,
        )

    @staticmethod
    def _object_field(payload: JsonObject, name: str) -> JsonObject:
        value = payload.get(name)
        if not isinstance(value, dict):
            raise AzureDevOpsResponseError(f"Azure DevOps response field {name!r} is not an object")
        return value

    @classmethod
    def _nested_string(cls, payload: JsonObject, object_name: str, field_name: str) -> str:
        nested = cls._object_field(payload, object_name)
        value = nested.get(field_name)
        if not isinstance(value, str) or not value:
            raise AzureDevOpsResponseError(
                f"Azure DevOps response field {object_name}.{field_name} is missing or invalid"
            )
        return value

    @staticmethod
    def _optional_string(payload: JsonObject, name: str) -> str:
        value = payload.get(name, "")
        if not isinstance(value, str):
            raise AzureDevOpsResponseError(f"Azure DevOps response field {name!r} is not a string")
        return value

    @staticmethod
    def _int_field(payload: JsonObject, name: str, default: int) -> int:
        value = payload.get(name, default)
        if not isinstance(value, int):
            raise AzureDevOpsResponseError(
                f"Azure DevOps response field {name!r} is not an integer"
            )
        return value

    @staticmethod
    def _object_list(payload: JsonObject, name: str) -> list[JsonObject]:
        value = payload.get(name)
        if not isinstance(value, list) or not all(isinstance(item, dict) for item in value):
            raise AzureDevOpsResponseError(
                f"Azure DevOps response field {name!r} is not a list of objects"
            )
        return value

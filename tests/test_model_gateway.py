from __future__ import annotations

import json
from dataclasses import dataclass

import httpx
import pytest

from ai_review_bot.git_repo import DiffStat, SearchMatch
from ai_review_bot.model_gateway import (
    ModelHTTPError,
    ModelResponseError,
    ModelToolError,
    OpenAIChatCompletionsGateway,
)
from ai_review_bot.models import ReviewFinding, Severity


@dataclass(frozen=True)
class FakeRequest:
    source_commit: str = "source-sha"
    target_commit: str = "target-sha"
    diff_base_commit: str = "reviewed-sha"
    diff: str = "@@ -1 +1 @@\n-old\n+new"
    changed_files: tuple[str, ...] = ("src/app.py",)
    diff_stat: DiffStat = DiffStat(files_changed=1, additions=1, deletions=1)
    tools: object | None = None
    question: str | None = None
    file_path: str | None = None
    line: int | None = None
    conversation: tuple[str, ...] = ()
    existing_findings: tuple[ReviewFinding, ...] = (
        ReviewFinding(
            severity=Severity.HIGH,
            confidence=0.95,
            title="Existing issue",
            evidence="Existing evidence",
            impact="Existing impact",
            suggestion="Existing suggestion",
            fingerprint="existing-fingerprint",
            path="src/app.py",
            line=3,
        ),
    )


class FakeTools:
    def __init__(self, *, file_content: str = "def changed():\n    return True\n") -> None:
        self.file_content = file_content
        self.calls: list[tuple[str, object]] = []

    def read_file(self, path: str, *, max_bytes: int | None = None) -> str:
        self.calls.append(("read_file", (path, max_bytes)))
        return self.file_content

    def search_code(
        self,
        query: str,
        *,
        paths: tuple[str, ...] | None = None,
        max_results: int = 50,
        case_sensitive: bool = False,
        regex: bool = False,
    ) -> tuple[SearchMatch, ...]:
        self.calls.append(
            (
                "search_code",
                (query, paths, max_results, case_sensitive, regex),
            )
        )
        return (SearchMatch(path="tests/test_app.py", line=7, text="assert changed()"),)


def gateway_for(
    handler: httpx.AsyncBaseTransport,
    *,
    max_tool_output_chars: int = 20_000,
) -> OpenAIChatCompletionsGateway:
    return OpenAIChatCompletionsGateway(
        "https://model.example/v1/",
        "secret-key",
        "review-model",
        transport=handler,
        max_tool_output_chars=max_tool_output_chars,
    )


@pytest.mark.asyncio
async def test_review_runs_tools_and_returns_structured_result() -> None:
    requests: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url == "https://model.example/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer secret-key"
        payload = json.loads(request.content)
        requests.append(payload)
        if len(requests) == 1:
            assert payload["model"] == "review-model"
            assert {tool["function"]["name"] for tool in payload["tools"]} == {
                "read_file",
                "search_code",
            }
            assert "不可信" in payload["messages"][0]["content"]
            assert "reviewed-sha" in payload["messages"][1]["content"]
            assert "existing-fingerprint" in payload["messages"][1]["content"]
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "read-1",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": json.dumps({"path": "src/app.py"}),
                                        },
                                    },
                                    {
                                        "id": "search-1",
                                        "type": "function",
                                        "function": {
                                            "name": "search_code",
                                            "arguments": json.dumps(
                                                {
                                                    "query": "changed",
                                                    "paths": ["src", "tests"],
                                                    "max_results": 5,
                                                }
                                            ),
                                        },
                                    },
                                ],
                            }
                        }
                    ]
                },
            )

        tool_messages = [
            message for message in payload["messages"] if message["role"] == "tool"
        ]
        assert [message["tool_call_id"] for message in tool_messages] == [
            "read-1",
            "search-1",
        ]
        assert "def changed" in tool_messages[0]["content"]
        assert "tests/test_app.py" in tool_messages[1]["content"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "summary": "One issue found",
                                    "findings": [
                                        {
                                            "severity": "medium",
                                            "confidence": 0.9,
                                            "title": "Missing assertion",
                                            "evidence": "The caller assumes a value.",
                                            "impact": "A regression can pass silently.",
                                            "suggestion": "Add the assertion.",
                                            "fingerprint": "tests/test_app.py:7:missing-assertion",
                                            "path": "tests/test_app.py",
                                            "line": 7,
                                        }
                                    ],
                                    "inspected_paths": ["src/app.py", "tests/test_app.py"],
                                }
                            ),
                        }
                    }
                ]
            },
        )

    tools = FakeTools()
    async with gateway_for(httpx.MockTransport(handler)) as gateway:
        result = await gateway.review(FakeRequest(), tools)

    assert result["summary"] == "One issue found"
    assert result["inspected_paths"] == ["src/app.py", "tests/test_app.py"]
    assert tools.calls == [
        ("read_file", ("src/app.py", None)),
        ("search_code", ("changed", ("src", "tests"), 5, False, False)),
    ]
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_answer_uses_request_context_and_returns_text() -> None:
    request_bodies: list[dict[str, object]] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        request_bodies.append(payload)
        if len(request_bodies) == 1:
            user_prompt = payload["messages"][1]["content"]
            assert "Why is this unsafe?" in user_prompt
            assert "src/app.py" in user_prompt
            assert "Previous question" in user_prompt
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "read-answer",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path":"src/app.py"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "It can return an unchecked value.",
                        }
                    }
                ]
            },
        )

    tools = FakeTools()
    request = FakeRequest(
        tools=tools,
        question="Why is this unsafe?",
        file_path="src/app.py",
        line=3,
        conversation=("Previous question", "Previous answer"),
    )
    async with gateway_for(httpx.MockTransport(handler)) as gateway:
        answer = await gateway.answer(
            request,
        )

    assert answer == "It can return an unchecked value."
    assert len(request_bodies) == 2


@pytest.mark.asyncio
async def test_tool_output_is_truncated_before_next_request() -> None:
    calls = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "long-read",
                                        "type": "function",
                                        "function": {
                                            "name": "read_file",
                                            "arguments": '{"path":"large.py"}',
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        payload = json.loads(request.content)
        tool_message = payload["messages"][-1]
        assert len(tool_message["content"]) <= 80
        assert "TRUNCATED" in tool_message["content"]
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": json.dumps(
                                {
                                    "summary": "Done",
                                    "findings": [],
                                    "inspected_paths": ["large.py"],
                                }
                            )
                        }
                    }
                ]
            },
        )

    async with gateway_for(
        httpx.MockTransport(handler),
        max_tool_output_chars=80,
    ) as gateway:
        await gateway.review(FakeRequest(), FakeTools(file_content="x" * 500))


@pytest.mark.asyncio
async def test_raises_clear_error_for_http_failure() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="rate limited")

    async with gateway_for(httpx.MockTransport(handler)) as gateway:
        with pytest.raises(ModelHTTPError, match="429.*rate limited") as error:
            await gateway.review(FakeRequest(), FakeTools())

    assert error.value.status_code == 429


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "message"),
    [
        ("read_file", "{", "invalid JSON"),
        ("delete_file", "{}", "unknown tool"),
        ("read_file", '{"path":42}', "path"),
    ],
)
async def test_rejects_bad_tool_calls(name: str, arguments: str, message: str) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "bad-call",
                                    "type": "function",
                                    "function": {"name": name, "arguments": arguments},
                                }
                            ],
                        }
                    }
                ]
            },
        )

    async with gateway_for(httpx.MockTransport(handler)) as gateway:
        with pytest.raises(ModelToolError, match=message):
            await gateway.review(FakeRequest(), FakeTools())


@pytest.mark.asyncio
async def test_rejects_non_json_review_result() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": "not JSON"}}]},
        )

    async with gateway_for(httpx.MockTransport(handler)) as gateway:
        with pytest.raises(ModelResponseError, match="valid JSON"):
            await gateway.review(FakeRequest(), FakeTools())

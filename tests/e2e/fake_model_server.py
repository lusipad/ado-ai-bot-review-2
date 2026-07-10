from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI

app = FastAPI(title="AI Review Bot E2E Fake Model")
stats = {"requests": 0, "tool_calls": 0, "review_responses": 0, "answers": 0}


@app.get("/stats")
async def get_stats() -> dict[str, int]:
    return dict(stats)


@app.post("/v1/chat/completions")
async def chat_completions(payload: dict[str, Any]) -> dict[str, Any]:
    stats["requests"] += 1
    messages = payload.get("messages", [])
    system = messages[0].get("content", "") if messages else ""
    has_tool_result = any(message.get("role") == "tool" for message in messages)

    if "PR 中针对代码的追问" in system:
        if not has_tool_result:
            stats["tool_calls"] += 1
            return _tool_call(
                "answer-read",
                "read_file",
                {"path": "src/concurrency/counter.py"},
            )
        stats["answers"] += 1
        return _text_response(
            "`src/concurrency/counter.py:12-13` 先读取再写回进程级共享变量，两个并发请求可能"
            "读到同一个旧值并丢失一次更新；应使用锁或原子存储。"
        )

    if not has_tool_result:
        stats["tool_calls"] += 1
        return _tool_call(
            "review-read",
            "read_file",
            {"path": "src/concurrency/counter.py"},
        )

    stats["review_responses"] += 1
    tool_text = "\n".join(
        str(message.get("content", ""))
        for message in messages
        if message.get("role") == "tool"
    )
    if "with _shared_lock" in tool_text:
        return _text_response(
            json.dumps(
                {
                    "summary": "原共享计数器问题已通过锁保护修复。",
                    "findings": [],
                    "inspected_paths": ["src/concurrency/counter.py"],
                },
                ensure_ascii=False,
            )
        )
    return _text_response(
        json.dumps(
            {
                "summary": "发现一个有具体代码证据的并发更新问题。",
                "findings": [
                    {
                        "severity": "high",
                        "confidence": 0.98,
                        "title": "共享计数器存在丢失更新",
                        "evidence": "unsafe_increment 对进程级 counter 执行非原子的读改写。",
                        "impact": "并发请求会丢失更新，返回值和实际调用次数不一致。",
                        "suggestion": "使用现有同步原语保护读改写，或改用原子/持久化计数器。",
                        "fingerprint": "e2e-counter-lost-update",
                        "path": "src/concurrency/counter.py",
                        "line": 12,
                    }
                ],
                "inspected_paths": [
                    "src/concurrency/counter.py",
                    "tests/test_counter.py",
                ],
            },
            ensure_ascii=False,
        )
    )


def _tool_call(call_id: str, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    return {
        "choices": [
            {
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": call_id,
                            "type": "function",
                            "function": {
                                "name": name,
                                "arguments": json.dumps(arguments),
                            },
                        }
                    ],
                }
            }
        ]
    }


def _text_response(content: str) -> dict[str, Any]:
    return {"choices": [{"message": {"role": "assistant", "content": content}}]}

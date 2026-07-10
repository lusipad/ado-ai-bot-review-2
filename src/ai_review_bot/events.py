from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

SUPPORTED_EVENT_TYPES = frozenset(
    {
        "git.pullrequest.created",
        "git.pullrequest.updated",
        "ms.vss-code.git-pullrequest-comment-event",
    }
)


class CommandKind(StrEnum):
    REVIEW = "review"
    RECHECK = "recheck"
    ASK = "ask"
    HELP = "help"


@dataclass(frozen=True, slots=True)
class BotCommand:
    kind: CommandKind
    argument: str | None = None


@dataclass(frozen=True, slots=True)
class HookComment:
    thread_id: int
    comment_id: int
    author_id: str
    content: str
    file_path: str | None = None
    line: int | None = None


@dataclass(frozen=True, slots=True)
class HookEvent:
    event_id: str
    event_type: str
    project: str
    repository_id: str
    pull_request_id: int
    comment: HookComment | None = None


class InvalidHookPayload(ValueError):
    pass


_THREAD_LINK = re.compile(r"/threads/(?P<thread>\d+)/comments/(?P<comment>\d+)", re.I)
_COMMAND = re.compile(r"^\s*/ai-review(?:\s+(?P<command>\S+))?(?:\s+(?P<body>.*))?$", re.S)


def parse_command(content: str) -> BotCommand | None:
    match = _COMMAND.match(content)
    if match is None:
        return None

    command = (match.group("command") or "help").lower()
    body = (match.group("body") or "").strip()
    if command == "review":
        return BotCommand(CommandKind.REVIEW)
    if command == "recheck":
        return BotCommand(CommandKind.RECHECK)
    if command == "ask" and body:
        return BotCommand(CommandKind.ASK, body)
    if command == "help" or (command == "ask" and not body):
        return BotCommand(CommandKind.HELP)
    return BotCommand(CommandKind.HELP)


def parse_hook(payload: Mapping[str, Any], default_project: str) -> HookEvent:
    event_id = _required_string(payload, "id")
    event_type = _required_string(payload, "eventType")
    if event_type not in SUPPORTED_EVENT_TYPES:
        raise InvalidHookPayload(f"unsupported event type: {event_type}")

    resource = _required_mapping(payload, "resource")
    pr = _mapping(resource.get("pullRequest")) or resource
    repository = _mapping(pr.get("repository")) or _mapping(resource.get("repository"))
    repository_id = _optional_string(repository, "id") if repository else None
    pull_request_id = _optional_int(pr, "pullRequestId")

    containers = _mapping(payload.get("resourceContainers"))
    project_container = _mapping(containers.get("project")) if containers else None
    project = (
        (_optional_string(project_container, "id") if project_container else None)
        or (_optional_string(project_container, "name") if project_container else None)
        or default_project
    )

    if repository_id is None:
        repository_id = _repository_from_links(resource)
    if pull_request_id is None:
        pull_request_id = _optional_int(resource, "pullRequestId")
    if repository_id is None or pull_request_id is None:
        raise InvalidHookPayload("repository id or pull request id is missing")

    comment = _parse_comment(resource) if event_type.endswith("comment-event") else None
    return HookEvent(
        event_id=event_id,
        event_type=event_type,
        project=project,
        repository_id=repository_id,
        pull_request_id=pull_request_id,
        comment=comment,
    )


def _parse_comment(resource: Mapping[str, Any]) -> HookComment:
    comment = _mapping(resource.get("comment"))
    if comment is None:
        raise InvalidHookPayload("comment event does not contain a comment")

    comment_id = _optional_int(comment, "id")
    author = _mapping(comment.get("author"))
    author_id = _optional_string(author, "id") if author else None
    content = _optional_string(comment, "content")

    thread_id = _optional_int(resource, "id") or _optional_int(resource, "threadId")
    if thread_id is None:
        links = _mapping(comment.get("_links"))
        self_link = _mapping(links.get("self")) if links else None
        href = _optional_string(self_link, "href") if self_link else None
        if href:
            match = _THREAD_LINK.search(href)
            if match:
                thread_id = int(match.group("thread"))
                comment_id = comment_id or int(match.group("comment"))

    thread_context = _mapping(resource.get("threadContext"))
    file_path = _optional_string(thread_context, "filePath") if thread_context else None
    right_start = _mapping(thread_context.get("rightFileStart")) if thread_context else None
    line = _optional_int(right_start, "line") if right_start else None

    if thread_id is None or comment_id is None or author_id is None or content is None:
        raise InvalidHookPayload("comment id, thread id, author id, or content is missing")
    return HookComment(thread_id, comment_id, author_id, content, file_path, line)


def _repository_from_links(resource: Mapping[str, Any]) -> str | None:
    links = _mapping(resource.get("_links"))
    repository = _mapping(links.get("repository")) if links else None
    href = _optional_string(repository, "href") if repository else None
    if not href:
        return None
    match = re.search(r"/repositories/([^/?]+)", href, re.I)
    return match.group(1) if match else None


def _mapping(value: object) -> Mapping[str, Any] | None:
    return value if isinstance(value, Mapping) else None


def _required_mapping(payload: Mapping[str, Any], key: str) -> Mapping[str, Any]:
    value = _mapping(payload.get(key))
    if value is None:
        raise InvalidHookPayload(f"{key} must be an object")
    return value


def _required_string(payload: Mapping[str, Any], key: str) -> str:
    value = _optional_string(payload, key)
    if value is None:
        raise InvalidHookPayload(f"{key} must be a non-empty string")
    return value


def _optional_string(payload: Mapping[str, Any] | None, key: str) -> str | None:
    if payload is None:
        return None
    value = payload.get(key)
    return value if isinstance(value, str) and value else None


def _optional_int(payload: Mapping[str, Any] | None, key: str) -> int | None:
    if payload is None:
        return None
    value = payload.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) else None

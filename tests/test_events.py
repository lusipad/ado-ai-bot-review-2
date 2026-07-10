from ai_review_bot.events import CommandKind, parse_command, parse_hook


def test_parse_commands_and_ignore_regular_comments() -> None:
    assert parse_command("looks good") is None
    assert parse_command("/ai-review review").kind is CommandKind.REVIEW  # type: ignore[union-attr]
    assert parse_command(" /ai-review recheck ").kind is CommandKind.RECHECK  # type: ignore[union-attr]
    command = parse_command("/ai-review ask why can this deadlock?")
    assert command is not None
    assert command.kind is CommandKind.ASK
    assert command.argument == "why can this deadlock?"
    assert parse_command("/ai-review ask").kind is CommandKind.HELP  # type: ignore[union-attr]


def test_parse_pull_request_comment_event() -> None:
    event = parse_hook(
        {
            "id": "event-1",
            "eventType": "ms.vss-code.git-pullrequest-comment-event",
            "resource": {
                "id": 7,
                "comment": {
                    "id": 2,
                    "author": {"id": "user-1"},
                    "content": "/ai-review review",
                },
                "pullRequest": {
                    "pullRequestId": 42,
                    "repository": {"id": "repo-1"},
                },
                "threadContext": {
                    "filePath": "/src/app.py",
                    "rightFileStart": {"line": 12, "offset": 1},
                },
            },
            "resourceContainers": {"project": {"id": "project-1"}},
        },
        "fallback-project",
    )

    assert event.repository_id == "repo-1"
    assert event.pull_request_id == 42
    assert event.project == "project-1"
    assert event.comment is not None
    assert event.comment.thread_id == 7
    assert event.comment.file_path == "/src/app.py"
    assert event.comment.line == 12

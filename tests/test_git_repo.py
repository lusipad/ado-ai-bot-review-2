from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from ai_review_bot.git_repo import (
    BinaryFileError,
    FileTooLargeError,
    GitRepoManager,
    UnsafePathError,
)


def run_git(repository: Path, *args: str) -> str:
    completed = subprocess.run(
        ("git", *args),
        cwd=repository,
        check=True,
        capture_output=True,
        text=True,
    )
    return completed.stdout.strip()


def commit_all(repository: Path, message: str) -> str:
    run_git(repository, "add", ".")
    run_git(repository, "commit", "-m", message)
    return run_git(repository, "rev-parse", "HEAD")


def make_repository(tmp_path: Path) -> tuple[Path, str, str]:
    repository = tmp_path / "source"
    repository.mkdir()
    run_git(repository, "init")
    run_git(repository, "config", "user.email", "review@example.test")
    run_git(repository, "config", "user.name", "Review Test")
    (repository / "src").mkdir()
    (repository / "src" / "app.py").write_text(
        "from helper import calculate\n\nprint(calculate(1))\n",
        encoding="utf-8",
    )
    (repository / "src" / "helper.py").write_text(
        "def calculate(value: int) -> int:\n    return value + 1\n",
        encoding="utf-8",
    )
    target = commit_all(repository, "base")

    (repository / "src" / "app.py").write_text(
        "from helper import calculate\n\nprint(calculate(2))\n",
        encoding="utf-8",
    )
    source = commit_all(repository, "change app")
    return repository, target, source


def test_checkout_uses_exact_commit_and_exposes_repository_context(tmp_path: Path) -> None:
    repository, target, source = make_repository(tmp_path)
    manager = GitRepoManager(tmp_path / "cache")

    with manager.checkout(repository, source) as checkout:
        assert checkout.commit == source
        assert checkout.changed_files(target) == ("src/app.py",)
        assert checkout.diff_stat(target).changed_lines == 2
        assert "calculate(2)" in checkout.diff(target)
        assert "return value + 1" in checkout.read_file("src/helper.py")
        assert checkout.search_code("calculate", paths=("src",))[0].path == "src/app.py"

    (repository / "src" / "app.py").write_text("print('later')\n", encoding="utf-8")
    commit_all(repository, "later commit")
    with manager.checkout(repository, source) as checkout:
        assert "calculate(2)" in checkout.read_file("src/app.py")
        assert "later" not in checkout.read_file("src/app.py")


def test_read_file_blocks_unsafe_binary_and_large_inputs_and_redacts_secrets(
    tmp_path: Path,
) -> None:
    repository, target, source = make_repository(tmp_path)
    (repository / "secrets.py").write_text(
        'api_key = "super-secret-value"\ntoken = "sk-abcdefghijklmnopqrstuv"\n',
        encoding="utf-8",
    )
    (repository / "binary.bin").write_bytes(b"text\x00binary")
    (repository / "large.txt").write_text("x" * 200, encoding="utf-8")
    source = commit_all(repository, "add protected inputs")
    manager = GitRepoManager(tmp_path / "cache", max_file_bytes=128)

    with manager.checkout(repository, source) as checkout:
        content = checkout.read_file("secrets.py")
        assert "super-secret-value" not in content
        assert "sk-abcdefghijklmnopqrstuv" not in content
        assert content.count("[REDACTED") == 2
        diff = checkout.diff(target)
        assert "super-secret-value" not in diff
        assert "sk-abcdefghijklmnopqrstuv" not in diff
        assert "[REDACTED" in diff
        with pytest.raises(UnsafePathError):
            checkout.read_file("../outside.txt")
        with pytest.raises(UnsafePathError):
            checkout.read_file("C:\\Windows\\system.ini")
        with pytest.raises(BinaryFileError):
            checkout.read_file("binary.bin")
        with pytest.raises(FileTooLargeError):
            checkout.read_file("large.txt")

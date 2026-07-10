from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath


class GitRepoError(RuntimeError):
    """Base error for repository preparation and inspection failures."""


class UnsafePathError(GitRepoError, ValueError):
    """Raised when a requested path could escape the checked-out repository."""


class BinaryFileError(GitRepoError):
    """Raised when a file is not safe to send to a text model."""


class FileTooLargeError(GitRepoError):
    """Raised when a file exceeds the configured model-input limit."""


@dataclass(frozen=True, slots=True)
class DiffStat:
    files_changed: int
    additions: int
    deletions: int
    binary_files: int = 0

    @property
    def changed_lines(self) -> int:
        return self.additions + self.deletions


@dataclass(frozen=True, slots=True)
class SearchMatch:
    path: str
    line: int
    text: str


_PRIVATE_KEY_RE = re.compile(
    r"-----BEGIN(?: [A-Z0-9]+)* PRIVATE KEY-----.*?"
    r"-----END(?: [A-Z0-9]+)* PRIVATE KEY-----",
    re.DOTALL,
)
_KNOWN_TOKEN_RES = (
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\b(?:ado|azd)pat_[A-Za-z0-9_-]{20,}\b", re.IGNORECASE),
)
_ASSIGNED_SECRET_RE = re.compile(
    r"(?im)(\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|"
    r"password|secret)\b\s*[:=]\s*)([\"']?)([^\s,;\"']{8,})([\"']?)"
)


def redact_secrets(text: str) -> str:
    """Redact common credentials while leaving surrounding source context intact."""

    redacted = _PRIVATE_KEY_RE.sub("[REDACTED PRIVATE KEY]", text)
    for pattern in _KNOWN_TOKEN_RES:
        redacted = pattern.sub("[REDACTED TOKEN]", redacted)

    def replace_assigned(match: re.Match[str]) -> str:
        quote = match.group(2) or match.group(4)
        return f"{match.group(1)}{quote}[REDACTED]{quote}"

    return _ASSIGNED_SECRET_RE.sub(replace_assigned, redacted)


class RepositoryCheckout:
    """An isolated, exact-commit, read-only view backed by a Git worktree."""

    def __init__(
        self,
        *,
        mirror_path: Path,
        root: Path,
        temporary_root: Path,
        commit: str,
        git_binary: str,
        max_file_bytes: int,
        max_diff_bytes: int,
    ) -> None:
        self.mirror_path = mirror_path
        self.root = root
        self.commit = commit
        self._temporary_root = temporary_root
        self._git_binary = git_binary
        self._max_file_bytes = max_file_bytes
        self._max_diff_bytes = max_diff_bytes
        self._closed = False

    def __enter__(self) -> RepositoryCheckout:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self.root.exists():
            self._run_git(
                "--git-dir",
                str(self.mirror_path),
                "worktree",
                "remove",
                "--force",
                str(self.root),
                check=False,
            )
        shutil.rmtree(self._temporary_root, ignore_errors=True)

    def diff(self, base_commit: str, *, context_lines: int = 3) -> str:
        _validate_revision(base_commit)
        if context_lines < 0 or context_lines > 1_000:
            raise ValueError("context_lines must be between 0 and 1000")
        completed = self._run_git(
            "diff",
            "--no-ext-diff",
            f"--unified={context_lines}",
            base_commit,
            self.commit,
            "--",
        )
        return redact_secrets(_decode_limited(completed.stdout, self._max_diff_bytes))

    def diff_stat(self, base_commit: str) -> DiffStat:
        _validate_revision(base_commit)
        completed = self._run_git(
            "diff",
            "--no-ext-diff",
            "--numstat",
            base_commit,
            self.commit,
            "--",
        )
        additions = 0
        deletions = 0
        files_changed = 0
        binary_files = 0
        for raw_line in completed.stdout.decode("utf-8", errors="replace").splitlines():
            parts = raw_line.split("\t", 2)
            if len(parts) != 3:
                continue
            files_changed += 1
            if parts[0] == "-" or parts[1] == "-":
                binary_files += 1
                continue
            additions += int(parts[0])
            deletions += int(parts[1])
        return DiffStat(
            files_changed=files_changed,
            additions=additions,
            deletions=deletions,
            binary_files=binary_files,
        )

    def changed_files(self, base_commit: str) -> tuple[str, ...]:
        _validate_revision(base_commit)
        completed = self._run_git(
            "diff",
            "--no-ext-diff",
            "--name-only",
            "-z",
            base_commit,
            self.commit,
            "--",
        )
        return _parse_nul_paths(completed.stdout)

    def list_files(self) -> tuple[str, ...]:
        completed = self._run_git("ls-files", "-z")
        return _parse_nul_paths(completed.stdout)

    def read_file(self, path: str, *, max_bytes: int | None = None) -> str:
        relative_path, absolute_path = self._safe_path(path)
        if not absolute_path.exists():
            raise FileNotFoundError(relative_path)
        if not absolute_path.is_file():
            raise IsADirectoryError(relative_path)

        limit = self._max_file_bytes if max_bytes is None else max_bytes
        if limit <= 0 or limit > self._max_file_bytes:
            raise ValueError(f"max_bytes must be between 1 and {self._max_file_bytes}")
        if absolute_path.stat().st_size > limit:
            raise FileTooLargeError(f"file exceeds {limit} bytes: {relative_path}")

        data = absolute_path.read_bytes()
        if _looks_binary(data):
            raise BinaryFileError(f"binary file is not available to the model: {relative_path}")
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise BinaryFileError(
                f"non-UTF-8 file is not available to the model: {relative_path}"
            ) from exc
        return redact_secrets(text)

    def search_code(
        self,
        query: str,
        *,
        paths: Sequence[str] | None = None,
        max_results: int = 50,
        case_sensitive: bool = False,
        regex: bool = False,
    ) -> tuple[SearchMatch, ...]:
        if not query:
            raise ValueError("query must not be empty")
        if max_results < 1 or max_results > 200:
            raise ValueError("max_results must be between 1 and 200")

        prefixes = tuple(self._normalise_search_prefix(path) for path in (paths or ()))
        flags = 0 if case_sensitive else re.IGNORECASE
        pattern = re.compile(query if regex else re.escape(query), flags)
        matches: list[SearchMatch] = []
        for path in self.list_files():
            if prefixes and not any(
                path == prefix or path.startswith(f"{prefix}/") for prefix in prefixes
            ):
                continue
            try:
                content = self.read_file(path)
            except (BinaryFileError, FileTooLargeError, FileNotFoundError):
                continue
            for line_number, line in enumerate(content.splitlines(), start=1):
                if pattern.search(line):
                    matches.append(
                        SearchMatch(path=path, line=line_number, text=line[:500])
                    )
                    if len(matches) >= max_results:
                        return tuple(matches)
        return tuple(matches)

    def _normalise_search_prefix(self, path: str) -> str:
        relative_path, _ = self._safe_path(path, require_existing=False)
        return relative_path.rstrip("/")

    def _safe_path(self, path: str, *, require_existing: bool = True) -> tuple[str, Path]:
        if not isinstance(path, str) or not path or "\x00" in path:
            raise UnsafePathError("repository path must be a non-empty string")
        normalised = path.replace("\\", "/")
        pure_path = PurePosixPath(normalised)
        if (
            pure_path.is_absolute()
            or any(part in {"", ".", ".."} for part in pure_path.parts)
            or re.match(r"^[A-Za-z]:", normalised)
        ):
            raise UnsafePathError(f"unsafe repository path: {path}")

        candidate = self.root.joinpath(*pure_path.parts)
        resolved_root = self.root.resolve()
        resolved_candidate = candidate.resolve(strict=False)
        try:
            resolved_candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise UnsafePathError(f"path escapes repository: {path}") from exc
        if require_existing and not candidate.exists():
            return pure_path.as_posix(), candidate
        return pure_path.as_posix(), candidate

    def _run_git(
        self, *args: str, check: bool = True
    ) -> subprocess.CompletedProcess[bytes]:
        return _run_command((self._git_binary, *args), cwd=self.root, check=check)


class GitRepoManager:
    """Maintain reusable bare mirrors and create isolated exact-commit worktrees."""

    def __init__(
        self,
        cache_dir: str | Path,
        *,
        git_binary: str = "git",
        max_file_bytes: int = 256_000,
        max_diff_bytes: int = 2_000_000,
        http_extra_header: str | None = None,
    ) -> None:
        if max_file_bytes <= 0 or max_diff_bytes <= 0:
            raise ValueError("file and diff limits must be positive")
        self.cache_dir = Path(cache_dir).resolve()
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._git_binary = git_binary
        self._max_file_bytes = max_file_bytes
        self._max_diff_bytes = max_diff_bytes
        self._git_environment: dict[str, str] = {}
        if http_extra_header:
            self._git_environment = {
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "http.extraHeader",
                "GIT_CONFIG_VALUE_0": http_extra_header,
            }
        self._lock = threading.Lock()

    def ensure_mirror(self, remote_url: str | Path) -> Path:
        remote = _normalise_remote(remote_url)
        mirror_path = self._mirror_path(remote)
        with self._lock:
            if mirror_path.exists():
                if not (mirror_path / "HEAD").exists():
                    raise GitRepoError(f"invalid Git mirror: {mirror_path}")
                self._run_git(
                    "--git-dir",
                    str(mirror_path),
                    "remote",
                    "set-url",
                    "origin",
                    remote,
                )
                return mirror_path

            temporary_path = mirror_path.with_name(f"{mirror_path.name}.creating-{os.getpid()}")
            shutil.rmtree(temporary_path, ignore_errors=True)
            try:
                self._run_git("clone", "--mirror", remote, str(temporary_path))
                temporary_path.replace(mirror_path)
            except Exception:
                shutil.rmtree(temporary_path, ignore_errors=True)
                raise
        return mirror_path

    def fetch(self, remote_url: str | Path, ref: str | None = None) -> Path:
        if ref is not None:
            _validate_revision(ref)
        mirror_path = self.ensure_mirror(remote_url)
        args = ["--git-dir", str(mirror_path), "fetch", "--prune", "origin"]
        if ref:
            args.append(ref)
        self._run_git(*args)
        return mirror_path

    def checkout(
        self,
        remote_url: str | Path,
        commit: str,
        *,
        fetch_ref: str | None = None,
    ) -> RepositoryCheckout:
        _validate_revision(commit)
        mirror_path = self.fetch(remote_url, fetch_ref)
        resolved_commit = self._run_git(
            "--git-dir",
            str(mirror_path),
            "rev-parse",
            "--verify",
            f"{commit}^{{commit}}",
        ).stdout.decode("ascii").strip()

        temporary_root = Path(tempfile.mkdtemp(prefix="ai-review-worktree-"))
        checkout_root = temporary_root / "checkout"
        try:
            self._run_git(
                "--git-dir",
                str(mirror_path),
                "worktree",
                "add",
                "--detach",
                str(checkout_root),
                resolved_commit,
            )
        except Exception:
            shutil.rmtree(temporary_root, ignore_errors=True)
            raise
        return RepositoryCheckout(
            mirror_path=mirror_path,
            root=checkout_root,
            temporary_root=temporary_root,
            commit=resolved_commit,
            git_binary=self._git_binary,
            max_file_bytes=self._max_file_bytes,
            max_diff_bytes=self._max_diff_bytes,
        )

    def _mirror_path(self, remote: str) -> Path:
        digest = hashlib.sha256(remote.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.git"

    def _run_git(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return _run_command(
            (self._git_binary, *args),
            cwd=self.cache_dir,
            extra_env=self._git_environment,
        )


def _normalise_remote(remote_url: str | Path) -> str:
    value = os.fspath(remote_url)
    if not value or "\x00" in value:
        raise ValueError("remote_url must be a non-empty path or URL")
    if "://" in value or re.match(r"^[^/\\]+@[^:]+:", value):
        return value
    return str(Path(value).resolve())


def _validate_revision(revision: str) -> None:
    if (
        not isinstance(revision, str)
        or not revision
        or revision.startswith("-")
        or any(character in revision for character in "\x00\r\n")
    ):
        raise ValueError("invalid Git revision")


def _parse_nul_paths(raw: bytes) -> tuple[str, ...]:
    return tuple(
        path.decode("utf-8", errors="surrogateescape").replace("\\", "/")
        for path in raw.split(b"\x00")
        if path
    )


def _looks_binary(data: bytes) -> bool:
    if not data:
        return False
    sample = data[:8_192]
    if b"\x00" in sample:
        return True
    control_bytes = sum(byte < 9 or 13 < byte < 32 for byte in sample)
    return control_bytes / len(sample) > 0.05


def _decode_limited(raw: bytes, limit: int) -> str:
    if len(raw) <= limit:
        return raw.decode("utf-8", errors="replace")
    return (
        raw[:limit].decode("utf-8", errors="ignore")
        + "\n\n[DIFF TRUNCATED: model input limit reached]\n"
    )


def _run_command(
    command: Sequence[str],
    *,
    cwd: Path,
    check: bool = True,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    environment = os.environ.copy()
    environment["GIT_TERMINAL_PROMPT"] = "0"
    environment.update(extra_env or {})
    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            check=False,
        )
    except OSError as exc:
        raise GitRepoError(f"unable to execute Git: {exc}") from exc
    if check and completed.returncode != 0:
        detail = completed.stderr.decode("utf-8", errors="replace").strip()
        raise GitRepoError(detail or f"Git exited with status {completed.returncode}")
    return completed

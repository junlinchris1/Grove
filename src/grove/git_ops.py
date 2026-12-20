from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    """Raised when a git command exits with a non-zero status."""


@dataclass(frozen=True)
class SnapshotDiff:
    files_changed: int
    insertions: int
    deletions: int
    file_statuses: dict[str, str]  # path -> "A" | "M" | "D" | ...
    patch: str


def run_git(
    cwd: Path,
    *args: str,
    check: bool = True,
    env: dict[str, str] | None = None,
    input_bytes: bytes | None = None,
) -> bytes:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd),
        env=env,
        input=input_bytes,
        capture_output=True,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        detail = err or out or f"exit code {proc.returncode}"
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout


def get_repo_root(path: Path) -> Path:
    out = run_git(path.resolve(), "rev-parse", "--show-toplevel")
    return Path(out.decode("utf-8").strip()).resolve()


def resolve_commit(repo_root: Path, ref: str = "HEAD") -> str:
    out = run_git(repo_root, "rev-parse", "--verify", f"{ref}^{{commit}}")
    return out.decode("utf-8").strip()


def ensure_grove_excluded(repo_root: Path) -> None:
    exclude_rel = run_git(repo_root, "rev-parse", "--git-path", "info/exclude").decode("utf-8").strip()
    exclude_path = Path(exclude_rel)
    if not exclude_path.is_absolute():
        exclude_path = repo_root / exclude_path
    exclude_path.parent.mkdir(parents=True, exist_ok=True)

    existing = exclude_path.read_text(encoding="utf-8") if exclude_path.exists() else ""
    lines = {line.strip() for line in existing.splitlines()}
    if ".grove/" not in lines and ".grove" not in lines:
        sep = "" if (not existing or existing.endswith("\n")) else "\n"
        exclude_path.write_text(f"{existing}{sep}.grove/\n", encoding="utf-8")


def get_dirty_paths(repo_root: Path) -> list[str]:
    out = run_git(repo_root, "status", "--porcelain", "--untracked-files=normal").decode("utf-8", errors="replace")
    dirty: list[str] = []
    for line in out.splitlines():
        if not line.strip():
            continue
        path_part = line[3:].strip()
        if path_part == ".grove" or path_part.startswith(".grove/"):
            continue
        dirty.append(line)
    return dirty


def create_worktree(
    repo_root: Path,
    worktree_path: Path,
    branch_name: str,
    base_commit: str,
) -> None:
    worktree_path.parent.mkdir(parents=True, exist_ok=True)
    run_git(repo_root, "worktree", "add", "-b", branch_name, str(worktree_path), base_commit)


def remove_worktree(
    repo_root: Path,
    worktree_path: Path,
    branch_name: str | None = None,
) -> None:
    if worktree_path.exists():
        try:
            run_git(repo_root, "worktree", "remove", "--force", str(worktree_path))
        except GitError:
            shutil.rmtree(worktree_path, ignore_errors=True)
            run_git(repo_root, "worktree", "prune", check=False)
    else:
        run_git(repo_root, "worktree", "prune", check=False)

    if branch_name:
        run_git(repo_root, "branch", "-D", branch_name, check=False)


def _stage_snapshot(
    worktree_path: Path,
    exclude_paths: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> None:
    """Stage tracked edits/deletions and non-ignored untracked files while skipping exclude_paths."""
    run_git(worktree_path, "add", "-u", env=env)

    ls_args = [
        "ls-files",
        "--others",
        "--exclude-standard",
        "-z",
        "--exclude=/.grove",
        "--exclude=__pycache__/",
        "--exclude=*.py[cod]",
    ]
    
    seen: set[str] = {".grove"}
    for raw in exclude_paths or []:
        cleaned = raw.strip().strip("/")
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            ls_args.append(f"--exclude=/{cleaned}")

    untracked = run_git(worktree_path, *ls_args, env=env)
    if untracked:
        run_git(
            worktree_path,
            "--literal-pathspecs",
            "add",
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
            env=env,
            input_bytes=untracked,
        )


def build_snapshot_diff(
    worktree_path: Path,
    base_commit: str,
    exclude_paths: list[str] | None = None,
) -> SnapshotDiff:
    """Compute full diff (committed + staged + unstaged + untracked) without mutating the worktree."""
    excludes = exclude_paths or []
    with tempfile.TemporaryDirectory(prefix="grove-idx-") as td:
        tmp_index = str(Path(td) / "index")
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = tmp_index

        run_git(worktree_path, "read-tree", "HEAD", env=env)
        _stage_snapshot(worktree_path, excludes, env=env)

        status_raw = run_git(
            worktree_path, "diff", "--cached", "--name-status", "--no-renames", base_commit, env=env
        ).decode("utf-8", errors="replace")

        file_statuses: dict[str, str] = {}
        for line in status_raw.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 1)
            if len(parts) == 2:
                file_statuses[parts[1]] = parts[0].strip()

        numstat_raw = run_git(
            worktree_path, "diff", "--cached", "--numstat", "--no-renames", base_commit, env=env
        ).decode("utf-8", errors="replace")

        insertions = 0
        deletions = 0
        for line in numstat_raw.splitlines():
            parts = line.split("\t")
            if len(parts) >= 3:
                if parts[0].isdigit():
                    insertions += int(parts[0])
                if parts[1].isdigit():
                    deletions += int(parts[1])

        patch_bytes = run_git(
            worktree_path, "diff", "--cached", "--binary", base_commit, env=env
        )

    return SnapshotDiff(
        files_changed=len(file_statuses),
        insertions=insertions,
        deletions=deletions,
        file_statuses=file_statuses,
        patch=patch_bytes.decode("utf-8", errors="replace"),
    )


def commit_worktree_snapshot(
    worktree_path: Path,
    message: str,
    exclude_paths: list[str] | None = None,
) -> bool:
    """Commit any uncommitted changes in a sandbox branch so blobs exist in shared git objects."""
    excludes = exclude_paths or []
    _stage_snapshot(worktree_path, excludes)
    staged = run_git(worktree_path, "diff", "--cached", "--name-only").decode("utf-8").strip()
    if not staged:
        return False
    run_git(
        worktree_path,
        "-c",
        "user.name=Grove",
        "-c",
        "user.email=grove@local",
        "commit",
        "--no-verify",
        "-m",
        message,
    )
    return True


def apply_sandbox_patch(repo_root: Path, worktree_path: Path, base_commit: str, exclude_paths: list[str]) -> bool:
    """Snapshot sandbox changes into git objects and 3-way apply them to repo_root's index + working tree."""
    commit_worktree_snapshot(worktree_path, "grove: snapshot", exclude_paths=exclude_paths)
    patch_bytes = run_git(worktree_path, "diff", "--binary", base_commit, "HEAD")
    if not patch_bytes.strip():
        return False
    run_git(repo_root, "apply", "--3way", "--index", input_bytes=patch_bytes)
    return True


def commit_staged(repo_root: Path, message: str) -> str:
    has_name = run_git(repo_root, "config", "user.name", check=False).decode("utf-8").strip()
    has_email = run_git(repo_root, "config", "user.email", check=False).decode("utf-8").strip()

    args: list[str] = []
    if not has_name:
        args.extend(["-c", "user.name=Grove"])
    if not has_email:
        args.extend(["-c", "user.email=grove@local"])
    args.extend(["commit", "-m", message])

    run_git(repo_root, *args)
    return resolve_commit(repo_root, "HEAD")
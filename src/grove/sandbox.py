from __future__ import annotations

import concurrent.futures
import json
import platform
import re
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

from grove.git_ops import (
    GitError,
    apply_sandbox_patch,
    build_snapshot_diff,
    commit_staged,
    create_worktree,
    ensure_grove_excluded,
    get_dirty_paths,
    get_repo_root,
    remove_worktree,
    resolve_commit,
)

SANDBOX_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")
DEFAULT_COW_CANDIDATES = (".venv", "node_modules")
MAX_OUTPUT_TAIL_CHARS = 4000

IntegrityPolicy = Literal["block", "warn", "allow"]


def _is_test_file(rel_path: str) -> bool:
    p = Path(rel_path)
    parts = {part.lower() for part in p.parts[:-1]}
    name = p.name.lower()
    if parts & {"test", "tests", "__tests__"}:
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith(("_test.py", "_test.go", "_test.rs")):
        return True
    if re.search(r"\.(test|spec)\.(js|jsx|ts|tsx|mjs|cjs)$", name):
        return True
    return False


def _clone_cow(src: Path, dst: Path) -> bool:
    if not src.exists():
        return False
    dst.parent.mkdir(parents=True, exist_ok=True)
    system = platform.system()

    if system == "Darwin":
        proc = subprocess.run(["cp", "-cR", str(src), str(dst)], capture_output=True)
        if proc.returncode == 0:
            return True
    elif system == "Linux":
        proc = subprocess.run(["cp", "-a", "--reflink=auto", str(src), str(dst)], capture_output=True)
        if proc.returncode == 0:
            return True

    if src.is_dir():
        shutil.copytree(src, dst, symlinks=True)
    else:
        shutil.copy2(src, dst)
    return True


def _runs_dir(repo_root: Path) -> Path:
    return repo_root / ".grove" / "runs"


def _manifest_path(repo_root: Path, run_id: str) -> Path:
    return _runs_dir(repo_root) / run_id / "manifest.json"


def _save_manifest(repo_root: Path, manifest: dict[str, Any]) -> None:
    path = _manifest_path(repo_root, manifest["run_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")


def _load_manifest(repo_root: Path, run_id: str) -> dict[str, Any]:
    path = _manifest_path(repo_root, run_id)
    if not path.exists():
        raise FileNotFoundError(f"Grove run '{run_id}' not found in {repo_root}")
    return json.loads(path.read_text(encoding="utf-8"))


def create_sandboxes(
    repo_path: str | Path,
    sandboxes: list[str],
    base_ref: str = "HEAD",
    cow_paths: list[str] | None = None,
) -> dict[str, Any]:
    if not sandboxes:
        raise ValueError("Provide at least one sandbox name.")

    unique_names: list[str] = []
    seen: set[str] = set()
    for name in sandboxes:
        cleaned = name.strip()
        if not SANDBOX_NAME_RE.match(cleaned):
            raise ValueError(
                f"Invalid sandbox name '{name}'. Use 1-64 alphanumeric, dot, underscore, or hyphen characters."
            )
        if cleaned in seen:
            raise ValueError(f"Duplicate sandbox name '{cleaned}'.")
        seen.add(cleaned)
        unique_names.append(cleaned)

    repo_root = get_repo_root(Path(repo_path))
    ensure_grove_excluded(repo_root)
    base_commit = resolve_commit(repo_root, base_ref)

    run_id = f"{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    requested_cow = (
        [p for p in DEFAULT_COW_CANDIDATES if (repo_root / p).exists()]
        if cow_paths is None
        else [p.strip().strip("/") for p in cow_paths if p.strip().strip("/")]
    )

    created: dict[str, dict[str, Any]] = {}
    try:
        for name in unique_names:
            wt_path = repo_root / ".grove" / "worktrees" / run_id / name
            branch = f"grove/{run_id}/{name}"
            create_worktree(repo_root, wt_path, branch, base_commit)

            cloned: list[str] = []
            for rel in requested_cow:
                src = (repo_root / rel).resolve()
                if not src.is_relative_to(repo_root):
                    raise ValueError(f"cow_path '{rel}' escapes repository root.")
                if _clone_cow(src, wt_path / rel):
                    cloned.append(rel)

            created[name] = {
                "name": name,
                "branch": branch,
                "path": str(wt_path),
                "cow_cloned": cloned,
                "last_verify": None,
            }
    except Exception:
        for info in created.values():
            remove_worktree(repo_root, Path(info["path"]), info["branch"])
        raise

    manifest: dict[str, Any] = {
        "run_id": run_id,
        "repo_root": str(repo_root),
        "base_ref": base_ref,
        "base_commit": base_commit,
        "cow_paths": requested_cow,
        "status": "active",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sandboxes": created,
    }
    _save_manifest(repo_root, manifest)

    return {
        "run_id": run_id,
        "repo_root": str(repo_root),
        "base_commit": base_commit,
        "sandboxes": list(created.values()),
        "next_step": (
            "Assign each parallel subagent strictly to its own sandbox `path`. "
            "Do not edit the main repo root directly. When done, call `grove_verify`."
        ),
    }


def _verify_single_sandbox(
    info: dict[str, Any],
    base_commit: str,
    cow_paths: list[str],
    test_cmd: str,
    test_integrity_policy: IntegrityPolicy,
    timeout_seconds: int,
) -> dict[str, Any]:
    wt_path = Path(info["path"])
    if not wt_path.exists():
        return {
            "name": info["name"],
            "passed": False,
            "error": f"Worktree path missing: {wt_path}",
        }

    diff = build_snapshot_diff(wt_path, base_commit, exclude_paths=cow_paths)

    # New test files ("A") are allowed; deleting ("D") or editing ("M") pre-existing tests triggers policy.
    tampered_tests = sorted(
        path
        for path, status in diff.file_statuses.items()
        if _is_test_file(path) and status != "A"
    )

    if tampered_tests and test_integrity_policy == "block":
        integrity_status = "blocked"
    elif tampered_tests and test_integrity_policy == "warn":
        integrity_status = "warn"
    else:
        integrity_status = "clean"

    started = time.monotonic()
    timed_out = False
    try:
        proc = subprocess.run(
            test_cmd,
            shell=True,
            cwd=str(wt_path),
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        exit_code = proc.returncode
        combined = (proc.stdout + ("\n" if proc.stdout and proc.stderr else "") + proc.stderr).strip()
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        exit_code = 124
        out = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
        err = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        detail = (out + "\n" + err).strip()
        combined = f"TIMEOUT after {timeout_seconds}s\n{detail}".strip()
        
    duration_sec = round(time.monotonic() - started, 2)
    output_tail = combined[-MAX_OUTPUT_TAIL_CHARS:] if len(combined) > MAX_OUTPUT_TAIL_CHARS else combined
    passed = (exit_code == 0) and (integrity_status != "blocked")

    return {
        "name": info["name"],
        "path": str(wt_path),
        "branch": info["branch"],
        "passed": passed,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "duration_sec": duration_sec,
        "has_changes": diff.files_changed > 0,
        "diff_stats": {
            "files_changed": diff.files_changed,
            "insertions": diff.insertions,
            "deletions": diff.deletions,
            "file_statuses": diff.file_statuses,
        },
        "test_integrity": {
            "policy": test_integrity_policy,
            "status": integrity_status,
            "tampered_test_files": tampered_tests,
        },
        "output_tail": output_tail,
    }


def verify_run(
    repo_path: str | Path,
    run_id: str,
    test_cmd: str,
    sandboxes: list[str] | None = None,
    test_integrity_policy: IntegrityPolicy = "block",
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    repo_root = get_repo_root(Path(repo_path))
    manifest = _load_manifest(repo_root, run_id)

    all_sandboxes: dict[str, dict[str, Any]] = manifest["sandboxes"]
    target_names = sandboxes if sandboxes is not None else list(all_sandboxes.keys())
    unknown = [n for n in target_names if n not in all_sandboxes]
    if unknown:
        raise ValueError(f"Unknown sandbox(es) in run '{run_id}': {unknown}")

    results_by_name: dict[str, dict[str, Any]] = {}
    max_workers = max(1, min(len(target_names), 4))
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        future_map = {
            pool.submit(
                _verify_single_sandbox,
                all_sandboxes[name],
                manifest["base_commit"],
                manifest.get("cow_paths", []),
                test_cmd,
                test_integrity_policy,
                timeout_seconds,
            ): name
            for name in target_names
        }
        for future in concurrent.futures.as_completed(future_map):
            name = future_map[future]
            res = future.result()
            results_by_name[name] = res
            all_sandboxes[name]["last_verify"] = {
                "passed": res.get("passed", False),
                "exit_code": res.get("exit_code"),
                "integrity_status": res.get("test_integrity", {}).get("status"),
                "files_changed": res.get("diff_stats", {}).get("files_changed", 0),
            }

    ordered_results = [results_by_name[n] for n in target_names]
    _save_manifest(repo_root, manifest)

    return {
        "run_id": run_id,
        "test_cmd": test_cmd,
        "passing_sandboxes": [r["name"] for r in ordered_results if r.get("passed")],
        "results": ordered_results,
    }


def get_sandbox_diff(
    repo_path: str | Path,
    run_id: str,
    sandbox: str,
    max_chars: int = 20000,
) -> dict[str, Any]:
    repo_root = get_repo_root(Path(repo_path))
    manifest = _load_manifest(repo_root, run_id)
    if sandbox not in manifest["sandboxes"]:
        raise ValueError(f"Unknown sandbox '{sandbox}' in run '{run_id}'.")

    info = manifest["sandboxes"][sandbox]
    diff = build_snapshot_diff(
        Path(info["path"]),
        manifest["base_commit"],
        exclude_paths=manifest.get("cow_paths", []),
    )

    truncated = len(diff.patch) > max_chars
    patch_text = diff.patch[:max_chars] + ("\n... [diff truncated]" if truncated else "")

    return {
        "run_id": run_id,
        "sandbox": sandbox,
        "files_changed": diff.files_changed,
        "insertions": diff.insertions,
        "deletions": diff.deletions,
        "file_statuses": diff.file_statuses,
        "truncated": truncated,
        "diff": patch_text,
    }


def apply_sandboxes(
    repo_path: str | Path,
    run_id: str,
    sandboxes: list[str],
    commit: bool = False,
    cleanup: bool = True,
) -> dict[str, Any]:
    if not sandboxes:
        raise ValueError("Provide at least one sandbox name to apply.")

    repo_root = get_repo_root(Path(repo_path))
    manifest = _load_manifest(repo_root, run_id)
    all_sandboxes: dict[str, dict[str, Any]] = manifest["sandboxes"]

    unknown = [n for n in sandboxes if n not in all_sandboxes]
    if unknown:
        raise ValueError(f"Unknown sandbox(es) in run '{run_id}': {unknown}")

    dirty = get_dirty_paths(repo_root)
    if dirty:
        raise RuntimeError(
            "Main repository has uncommitted changes. Commit or stash them before applying: "
            + ", ".join(dirty[:10])
        )

    applied: list[str] = []
    skipped_empty: list[str] = []
    cow_paths = manifest.get("cow_paths", [])

    try:
        for name in sandboxes:
            info = all_sandboxes[name]
            did_apply = apply_sandbox_patch(
                repo_root,
                Path(info["path"]),
                manifest["base_commit"],
                exclude_paths=cow_paths,
            )
            if did_apply:
                applied.append(name)
            else:
                skipped_empty.append(name)
    except GitError as exc:
        raise RuntimeError(
            f"Failed applying sandbox '{name}' (conflict or patch error). "
            f"Sandboxes were preserved for inspection. Detail: {exc}"
        ) from exc

    commit_sha: str | None = None
    if commit and applied:
        commit_sha = commit_staged(repo_root, f"grove: apply {', '.join(applied)} ({run_id})")

    cleaned_up = False
    if cleanup:
        rollback_run(repo_root, run_id)
        cleaned_up = True
    else:
        manifest["status"] = "applied"
        manifest["applied_sandboxes"] = applied
        _save_manifest(repo_root, manifest)

    return {
        "run_id": run_id,
        "applied": applied,
        "skipped_empty": skipped_empty,
        "staged_in_main_repo": bool(applied and not commit),
        "commit_sha": commit_sha,
        "cleaned_up": cleaned_up,
    }


def rollback_run(repo_path: str | Path, run_id: str) -> dict[str, Any]:
    repo_root = get_repo_root(Path(repo_path))
    manifest = _load_manifest(repo_root, run_id)

    removed_sandboxes: list[str] = []
    for name, info in manifest["sandboxes"].items():
        remove_worktree(repo_root, Path(info["path"]), info["branch"])
        removed_sandboxes.append(name)

    run_wt_dir = repo_root / ".grove" / "worktrees" / run_id
    if run_wt_dir.exists():
        shutil.rmtree(run_wt_dir, ignore_errors=True)

    manifest["status"] = "rolled_back"
    _save_manifest(repo_root, manifest)

    return {
        "run_id": run_id,
        "removed_sandboxes": removed_sandboxes,
        "status": "rolled_back",
    }
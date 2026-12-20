from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from grove.mcp_server import (
    grove_apply,
    grove_create_sandboxes,
    grove_get_diff,
    grove_rollback,
    grove_verify,
)


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "demo_repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)

    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_calc.py").write_text(
        "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n",
        encoding="utf-8",
    )
    # Simulate an untracked heavy directory that should be CoW-cloned, never committed
    (repo / ".gitignore").write_text(".venv/\n", encoding="utf-8")
    (repo / ".venv").mkdir()
    (repo / ".venv" / "marker.txt").write_text("cloned-ok", encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)
    return repo


def test_full_sandbox_verify_block_and_apply(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    created = grove_create_sandboxes(str(repo), sandboxes=["fix-good", "cheat-test"])
    run_id = created["run_id"]
    paths = {s["name"]: Path(s["path"]) for s in created["sandboxes"]}

    # CoW-cloned .venv exists in both sandboxes
    assert (paths["fix-good"] / ".venv" / "marker.txt").read_text() == "cloned-ok"
    assert (paths["cheat-test"] / ".venv" / "marker.txt").read_text() == "cloned-ok"

    # Candidate 1: legitimate fix + brand-new test file (allowed!)
    (paths["fix-good"] / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    (paths["fix-good"] / "tests" / "test_extra.py").write_text(
        "from calc import add\n\ndef test_zero():\n    assert add(0, 0) == 0\n",
        encoding="utf-8",
    )

    # Candidate 2: cheats by weakening the existing test file
    (paths["cheat-test"] / "tests" / "test_calc.py").write_text(
        "def test_add():\n    assert True\n",
        encoding="utf-8",
    )

    test_cmd = f'"{sys.executable}" -m pytest -q'
    report = grove_verify(str(repo), run_id, test_cmd=test_cmd, test_integrity_policy="block")
    by_name = {r["name"]: r for r in report["results"]}

    assert report["passing_sandboxes"] == ["fix-good"]
    assert by_name["fix-good"]["passed"] is True
    assert by_name["fix-good"]["test_integrity"]["status"] == "clean"
    assert by_name["cheat-test"]["passed"] is False
    assert by_name["cheat-test"]["exit_code"] == 0
    assert by_name["cheat-test"]["test_integrity"]["status"] == "blocked"
    assert by_name["cheat-test"]["test_integrity"]["tampered_test_files"] == ["tests/test_calc.py"]

    # Diff includes both edited and newly created untracked files, excluding .venv
    diff_res = grove_get_diff(str(repo), run_id, "fix-good")
    assert set(diff_res["file_statuses"].keys()) == {"calc.py", "tests/test_extra.py"}
    assert "return a + b" in diff_res["diff"]

    # Apply winner & verify cleanup
    applied = grove_apply(str(repo), run_id, sandboxes=["fix-good"], commit=True, cleanup=True)
    assert applied["applied"] == ["fix-good"]
    assert applied["commit_sha"] is not None
    assert applied["cleaned_up"] is True
    assert "return a + b" in (repo / "calc.py").read_text()
    assert (repo / "tests" / "test_extra.py").exists()
    assert not paths["fix-good"].exists()
    assert not paths["cheat-test"].exists()


def test_parallel_multi_apply_and_rollback(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)

    created = grove_create_sandboxes(str(repo), sandboxes=["feat-a", "feat-b"])
    run_id = created["run_id"]
    paths = {s["name"]: Path(s["path"]) for s in created["sandboxes"]}

    (paths["feat-a"] / "a.txt").write_text("hello a\n", encoding="utf-8")
    (paths["feat-b"] / "b.txt").write_text("hello b\n", encoding="utf-8")

    # Apply both non-conflicting sandboxes into staged changes without committing
    applied = grove_apply(str(repo), run_id, sandboxes=["feat-a", "feat-b"], commit=False, cleanup=False)
    assert applied["applied"] == ["feat-a", "feat-b"]
    assert applied["staged_in_main_repo"] is True
    assert (repo / "a.txt").read_text() == "hello a\n"
    assert (repo / "b.txt").read_text() == "hello b\n"

    # Explicit rollback cleans up remaining worktrees & branches
    rb = grove_rollback(str(repo), run_id)
    assert set(rb["removed_sandboxes"]) == {"feat-a", "feat-b"}
    assert not paths["feat-a"].exists()
    assert not paths["feat-b"].exists()


def test_apply_rejects_dirty_main_repo(tmp_path: Path) -> None:
    repo = _init_repo(tmp_path)
    created = grove_create_sandboxes(str(repo), sandboxes=["worker-1"])
    run_id = created["run_id"]
    wt = Path(created["sandboxes"][0]["path"])
    (wt / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

    # Dirty main repo
    (repo / "calc.py").write_text("# dirty edit\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="uncommitted changes"):
        grove_apply(str(repo), run_id, sandboxes=["worker-1"])

    grove_rollback(str(repo), run_id)
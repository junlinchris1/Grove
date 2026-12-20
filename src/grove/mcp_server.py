from __future__ import annotations

from typing import Any, Literal

try:
    from mcp.server import MCPServer
except ImportError:  # pragma: no cover - fallback if mcp 1.x is installed
    from mcp.server.fastmcp import FastMCP as MCPServer  # type: ignore[no-redef]

from grove.sandbox import (
    apply_sandboxes,
    create_sandboxes,
    get_sandbox_diff,
    rollback_run,
    verify_run,
)

mcp = MCPServer("grove")


@mcp.tool()
def grove_create_sandboxes(
    repo_path: str,
    sandboxes: list[str],
    base_ref: str = "HEAD",
    cow_paths: list[str] | None = None,
) -> dict[str, Any]:
    """Create isolated git-worktree sandboxes inside `.grove/worktrees/<run_id>/` with instant CoW cloning.

    Use this before spawning parallel subagents so each subagent edits inside its own isolated `path`.
    If `cow_paths` is omitted, Grove automatically CoW-clones `.venv` and `node_modules` when present.
    """
    return create_sandboxes(
        repo_path=repo_path,
        sandboxes=sandboxes,
        base_ref=base_ref,
        cow_paths=cow_paths,
    )


@mcp.tool()
def grove_verify(
    repo_path: str,
    run_id: str,
    test_cmd: str,
    sandboxes: list[str] | None = None,
    test_integrity_policy: Literal["block", "warn", "allow"] = "block",
    timeout_seconds: int = 120,
) -> dict[str, Any]:
    """Deterministically run `test_cmd` across sandboxes, enforce test-integrity checks, and collect diff stats.

    Under `test_integrity_policy="block"` (default), adding new test files is allowed, while deleting or
    modifying pre-existing test files blocks the candidate from passing.
    """
    return verify_run(
        repo_path=repo_path,
        run_id=run_id,
        test_cmd=test_cmd,
        sandboxes=sandboxes,
        test_integrity_policy=test_integrity_policy,
        timeout_seconds=timeout_seconds,
    )


@mcp.tool()
def grove_get_diff(
    repo_path: str,
    run_id: str,
    sandbox: str,
    max_chars: int = 20000,
) -> dict[str, Any]:
    """Return the full unified git diff (including uncommitted and untracked files) for a sandbox."""
    return get_sandbox_diff(
        repo_path=repo_path,
        run_id=run_id,
        sandbox=sandbox,
        max_chars=max_chars,
    )


@mcp.tool()
def grove_apply(
    repo_path: str,
    run_id: str,
    sandboxes: list[str],
    commit: bool = False,
    cleanup: bool = True,
) -> dict[str, Any]:
    """Apply one or more verified sandboxes back into the main repository via 3-way patch apply.

    By default (`commit=False`), changes are staged in the main repo for your review and temporary
    worktrees/branches are cleaned up (`cleanup=True`).
    """
    return apply_sandboxes(
        repo_path=repo_path,
        run_id=run_id,
        sandboxes=sandboxes,
        commit=commit,
        cleanup=cleanup,
    )


@mcp.tool()
def grove_rollback(
    repo_path: str,
    run_id: str,
) -> dict[str, Any]:
    """Remove all temporary worktrees and branches created for `run_id` without touching the main repo."""
    return rollback_run(repo_path=repo_path, run_id=run_id)


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    main()
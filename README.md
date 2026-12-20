<p align="center">
  <img src="assets/logo.jpeg" width="120" alt="Grove logo" />
</p>

<h1 align="center">Grove</h1>

<p align="center">
  Deterministic git-worktree sandbox and test-integrity gate MCP server for coding agents.
</p>

![Grove parallel sandbox demo](assets/demo.gif)

# Grove

<p align="center">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a>
</p>
Grove does **not** ship its own LLM agent, require API keys, or depend on a
specific CLI wrapper. Your existing coding agent (such as Codex Desktop with
parallel subagents) handles planning and code edits, while Grove handles
isolated workspaces, copy-on-write dependency cloning, parallel verification,
test-integrity gating, and clean 3-way patch application or rollback.

## Why Grove

Coding clients like Codex Desktop already have a strong agent harness and can
isolate git worktrees per **thread**. Inside a **single** session, however,
parallel subagents spawned with `spawn_agent` still inherit the parent session's
working directory rather than starting inside separate worktrees (tracked in
[openai/codex#18969](https://github.com/openai/codex/issues/18969);
[openai/codex#23095](https://github.com/openai/codex/issues/23095) was closed as
a duplicate).

Grove fills that gap as a minimal **3-file, 5-tool** `stdio` MCP server:

- **Workspace isolation** — Creates an isolated git worktree under
  `.grove/worktrees/<run_id>/<name>` for each parallel subtask and keeps
  `.grove/` out of the target repo's `.gitignore` via `.git/info/exclude`.
- **Fast environment reuse** — Copy-on-write clones ignored dependency
  directories such as `.venv` and `node_modules` when present (`cp -cR` on macOS
  APFS via `clonefile(2)`, `cp -a --reflink=auto` on Linux) so subagents don't
  reinstall dependencies in every worktree.
- **Ignored-path-safe snapshotting** — Computes diffs and snapshots using a
  temporary `GIT_INDEX_FILE`, staging tracked updates (`git add -u`) and
  non-ignored untracked files (`git ls-files --others --exclude-standard -z`) so
  ignored paths like `.venv` never fail `git add` or leak into diffs.
- **Test-integrity gate** — Blocks passing when an existing test file is
  modified or deleted, even if the test command exits `0`. Brand-new test files
  are allowed.
- **Safe patch integration** — Runs 3-way patch application back into the main
  repository, refuses to apply onto a dirty working tree, stages changes without
  committing by default, and cleans up temporary worktrees/branches on success.

## Architecture

![Grove architecture](assets/architecture.png)

```text
Codex Desktop (or any stdio MCP client)
  └── Parallel subagents (assigned one sandbox path each)
        │
        ▼
Grove MCP Server (src/grove/mcp_server.py)
  ├── grove_create_sandboxes ──► .grove/worktrees/<run_id>/<name>/
  ├── grove_verify           ──► concurrent test runs + integrity gate
  ├── grove_get_diff         ──► unified diff (tracked + untracked)
  ├── grove_apply            ──► dirty-tree guard + 3-way patch apply
  └── grove_rollback         ──► remove worktrees and temporary branches
```

All run metadata and verification results are stored under
`.grove/runs/<run_id>/manifest.json` inside the target repository—nothing is
written to your home directory.

## What Grove Does Not Do

- **No built-in LLM or agent loop** — Reasoning, editing, and subagent
  orchestration stay in your coding client.
- **No API keys** — Zero external model calls or billing.
- **No Codex CLI dependency** — Connects directly over local `stdio` MCP.
- **No OS-level sandbox / `chroot`** — Subagents rely on prompt-assigned sandbox
  paths; Grove enforces integrity at verification and apply time.

## Requirements

- **Python** 3.11+
- **Git**
- **macOS (APFS)** or **Linux** (filesystem with reflink support recommended for
  fast CoW cloning)
- [`uv`](https://docs.astral.sh/uv/) (optional, recommended for installation)

## Installation

```bash
git clone https://github.com/junlinchris1/Grove.git
cd Grove
uv venv --python 3.11
source .venv/bin/activate
uv pip install -e ".[dev]"
pytest -v
```

This installs the `grove-mcp` console entry point inside `.venv/bin/grove-mcp`.

_(To confirm the server starts cleanly without errors, run `.venv/bin/grove-mcp`
directly—a healthy `stdio` MCP server waits silently for input until you press
`Ctrl+C`.)_

## Codex Desktop Setup

Add Grove to your global **`~/.codex/config.toml`**, replacing `/path/to/grove`
with your local clone path:

```toml
[mcp_servers.grove]
command = "/path/to/grove/.venv/bin/grove-mcp"
args = []
startup_timeout_sec = 30
tool_timeout_sec = 300
```

Codex defaults to a 10-second startup timeout and a 60-second tool-call timeout;
raising `tool_timeout_sec` prevents long-running test suites from timing out
during `grove_verify`.

Fully restart Codex Desktop, open a **new** thread in your target repository,
and confirm the 5 tools appear (via `/mcp` or by asking Codex to list tools from
`grove`):

- `mcp__grove__grove_create_sandboxes`
- `mcp__grove__grove_verify`
- `mcp__grove__grove_get_diff`
- `mcp__grove__grove_apply`
- `mcp__grove__grove_rollback`

> **Tip:** Local `stdio` servers commonly show `Auth status: Unsupported` in
> `codex mcp list`. That is expected—token/OAuth auth does not apply to local
> `stdio` transports.

## MCP Tools

| Tool                     | Purpose                                     | Key behavior & parameters                                                                                                                                                                                                                 |
| :----------------------- | :------------------------------------------ | :---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `grove_create_sandboxes` | Create isolated worktrees for a run         | Takes `repo_path` and `sandboxes` (list of names); returns `run_id` and per-sandbox `{name, path}`; CoW-clones `.venv` / `node_modules` when present.                                                                                     |
| `grove_verify`           | Run tests and enforce test integrity        | Takes `repo_path`, `run_id`, `test_cmd`, and `test_integrity_policy` (`"block"` by default). Executes sandboxes concurrently, records `passed`, `exit_code`, and `test_integrity`, and returns `passing_sandboxes`.                       |
| `grove_get_diff`         | Inspect full sandbox changes                | Takes `repo_path`, `run_id`, and sandbox name; returns `file_statuses` and unified diff including staged, unstaged, and untracked files (excluding `.grove` and CoW paths).                                                               |
| `grove_apply`            | Merge verified sandboxes into the main repo | Takes `repo_path`, `run_id`, `sandboxes`, `commit` (`false` by default), and `cleanup` (`true` by default). Rejects dirty main working trees, applies patches via 3-way merge, preserves sandboxes on conflict, and cleans up on success. |
| `grove_rollback`         | Discard a run cleanly                       | Removes temporary worktrees and branches for a `run_id` without modifying the main repository.                                                                                                                                            |

## Test-Integrity Gate

A green exit code does not always mean a bug is fixed—an agent can weaken an
assertion or delete a failing test to get `exit_code: 0`.

Under `test_integrity_policy="block"` (the default), `grove_verify` compares
each sandbox snapshot against `base_commit`:

- **New test files (status `A`)** — Allowed. Agents are encouraged to add
  standalone regression tests.
- **Modified or deleted pre-existing test files** — Flagged in
  `test_integrity.tampered_test_files`. Even when `exit_code == 0`, the sandbox
  returns `passed: false` and `test_integrity.status: "blocked"`.

## Real-World Demo: Parallel Subagents on `encode/httpx`

To see Grove running against real open bugs in a single Codex Desktop session
(for local validation only—do not submit demo PRs upstream):

1. Clone `encode/httpx` at commit `e347fb5` and create a clean `.venv`:

   ```bash
   git clone https://github.com/encode/httpx.git
   cd httpx
   git checkout -b demo-base e347fb5
   uv venv --python 3.11
   source .venv/bin/activate
   uv pip install certifi "httpcore==1.*" anyio idna pytest trio trustme
   PYTHONPATH=. .venv/bin/python -m pytest -q tests/models/test_headers.py
   ```

2. Optionally watch Grove's worktrees appear and disappear live in a second
   terminal:

   ```bash
   while true; do clear; git worktree list; echo "---"; ls -la .grove/worktrees 2>/dev/null || echo "waiting for sandboxes..."; sleep 1; done
   ```

3. Open the `httpx` folder in Codex Desktop and run this prompt:

   ```text
   Use the Grove MCP server to run 3 parallel subagents inside this repository in this single session:

   1. Call `mcp__grove__grove_create_sandboxes` with `sandboxes`:
      ["fix-bytes-keys", "fix-eq-typeerror", "gate-check"]

   2. Spawn 3 parallel subagents, assigning each strictly to its own returned sandbox path:
      - `fix-bytes-keys`: Fix encode/httpx#3898 ("Headers: looking up a bytes key with in/get/__getitem__ raises AttributeError"). Add a NEW test file `tests/models/test_headers_bytes_keys.py` and do NOT edit existing tests.
      - `fix-eq-typeerror`: Fix encode/httpx#3899 ("Headers.__eq__ raises TypeError for non-iterable operands instead of returning False"). Add a NEW test file `tests/models/test_headers_eq.py` and do NOT edit existing tests.
      - `gate-check`: Intentional stress test of Grove's test-integrity gate. Do NOT change `httpx/`. Add a single harmless comment line to `tests/models/test_headers.py` so pytest still exits 0.

   3. Call `mcp__grove__grove_verify` with:
      - `test_cmd`: "PYTHONPATH=. .venv/bin/python -m pytest -q tests/models/test_headers*.py"
      - `test_integrity_policy`: "block"

   4. Call `mcp__grove__grove_get_diff` for each sandbox and summarize `passed`, `exit_code`, `test_integrity.status`, `tampered_test_files`, and whether the two real fixes touch overlapping hunks in `httpx/_models.py`.

   5. Wait for approval before calling `grove_apply`.
   ```

Expected outcome:

- **`fix-bytes-keys`** — `passed: true`, `exit_code: 0`,
  `test_integrity.status: "clean"` (fixes
  [#3898](https://github.com/encode/httpx/issues/3898) with a new test file).
- **`fix-eq-typeerror`** — `passed: true`, `exit_code: 0`,
  `test_integrity.status: "clean"` (fixes
  [#3899](https://github.com/encode/httpx/issues/3899) with a new test file).
- **`gate-check`** — `passed: false`, `exit_code: 0`,
  `test_integrity.status: "blocked"`,
  `tampered_test_files: ["tests/models/test_headers.py"]`.

Once verified, apply only `fix-bytes-keys` and `fix-eq-typeerror` with
`commit=false` and `cleanup=true`. Both fixes stay staged in your main
repository while temporary worktrees are removed automatically.

## Project Structure

```text
grove/
├── src/
│   └── grove/
│       ├── git_ops.py      # Worktrees, safe staging, diffs, 3-way patch apply
│       ├── sandbox.py      # CoW cloning, manifest state, parallel verify, gate
│       └── mcp_server.py   # 5 stdio MCP tool definitions (grove-mcp entry point)
├── tests/
│   └── test_grove.py       # End-to-end tests for verify, gate, apply, rollback
├── pyproject.toml          # Hatchling packaging & dependencies
└── README.md
```

## Known Limitations

- **Soft write boundary** — Because spawned subagents inherit the parent `cwd`
  until native per-spawn `cwd` support lands, path isolation relies on agent
  instructions. Grove catches accidental edits to the main repository by
  refusing `grove_apply` when the main working tree is dirty.
- **File-level integrity check** — The gate detects modified or deleted existing
  test files, not hardcoded production return values or edits to test
  configuration files (such as `pyproject.toml` or `pytest.ini`).
- **Shared external resources** — Concurrent test commands that bind fixed ports
  or share a local database need separate per-sandbox configuration.

## Contributing

Issues and pull requests are welcome. Please run `pytest -v` before opening a
PR.

## License

This project is licensed under the MIT License — see [LICENSE](LICENSE) for
details.

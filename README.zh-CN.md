<p align="center">
  <img src="assets/logo.jpeg" width="120" alt="Grove logo" />
</p>

<h1 align="center">Grove</h1>

<p align="center">
  面向编程 Agent 的确定性 git-worktree 沙盒与测试完整性闸门 MCP 服务器。
</p>

<p align="center">
  <a href="README.md">English</a> | <strong>简体中文</strong>
</p>

![Grove parallel sandbox demo](assets/demo.gif)

Grove **不内置** LLM Agent，不需要 API Key，也不依赖特定 CLI
包装器。你现有的编程客户端（例如支持并行 subagent 的 Codex
Desktop）负责规划和写代码，Grove
负责提供隔离工作区、写时复制依赖克隆、并行测试验证、测试完整性闸门，以及安全的
3-way 补丁合入与回滚。

## 为什么做 Grove

像 Codex Desktop 这样的编程客户端已经具备很强的 Agent Harness，也能按
**thread（会话）** 隔离 git worktree。但在**同一个**会话里，通过 `spawn_agent`
启动的并行 subagent 仍然会继承父会话的工作目录，而不是自动运行在各自独立的
worktree 中（见
[openai/codex#18969](https://github.com/openai/codex/issues/18969)；[openai/codex#23095](https://github.com/openai/codex/issues/23095)
已作为重复 issue 关闭）。

Grove 作为一个极简的 **3 文件、5 工具** `stdio` MCP 服务器补齐了这个缺口：

- **工作区隔离** — 为每个并行子任务在 `.grove/worktrees/<run_id>/<name>`
  下创建独立的 git worktree，并通过 `.git/info/exclude` 忽略
  `.grove/`，不污染目标仓库的 `.gitignore`。
- **快速复用运行环境** — 若存在 `.venv` 或 `node_modules`
  等被忽略的依赖目录，通过写时复制（CoW）克隆（macOS APFS 使用基于
  `clonefile(2)` 的 `cp -cR`，Linux 使用 `cp -a --reflink=auto`），避免每个
  worktree 重复安装依赖。
- **安全的忽略路径快照** — 使用临时 `GIT_INDEX_FILE` 计算 diff
  与快照，仅暂存已跟踪文件的修改（`git add -u`）和未被忽略的新文件（`git ls-files --others --exclude-standard -z`），避免
  `.venv` 等路径导致 `git add` 报错或混入 diff。
- **测试完整性闸门** — 只要现有测试文件被修改或删除，即使测试命令退出码为 `0`
  也会拦截并判为失败；允许新增独立的回归测试文件。
- **安全补丁合入** — 通过 3-way
  合并将补丁应用回主仓库；若主仓库工作区不干净则拒绝合入；默认只暂存不自动提交；合入成功后自动清理临时
  worktree 与分支。

## 架构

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

所有运行元数据与验证结果都保存在目标仓库的 `.grove/runs/<run_id>/manifest.json`
中，不会写入你的用户主目录。

## Grove 不做什么

- **不内置 LLM 或 Agent 循环** — 推理、编辑和 subagent
  调度仍由你的编程客户端负责。
- **不需要 API Key** — 零外部模型调用与额外账单。
- **不依赖 Codex CLI** — 直接通过本地 `stdio` MCP 连接。
- **不是操作系统级沙盒 / `chroot`** — subagent 依赖 prompt 分配的沙盒路径；Grove
  在验证和合入阶段强制保证完整性。

## 环境要求

- **Python** 3.11+
- **Git**
- **macOS (APFS)** 或 **Linux**（推荐支持 reflink 的文件系统以获得快速 CoW
  克隆）
- [`uv`](https://docs.astral.sh/uv/)（可选，推荐用于安装）

## 安装

```bash
git clone https://github.com/junlinchris1/Grove.git
cd Grove
uv venv --python 3.11
source .venv/bin/activate
uv pip install -e ".[dev]"
pytest -v
```

安装后会在 `.venv/bin/grove-mcp` 生成 `grove-mcp` 可执行入口。

_（如需确认服务器能正常启动且无报错，直接运行 `.venv/bin/grove-mcp`：健康的
`stdio` MCP 服务器会静默等待输入，按 `Ctrl+C` 退出即可。）_

## Codex Desktop 配置

将 Grove 添加到全局配置文件 **`~/.codex/config.toml`** 中，并把 `/path/to/grove`
替换为你的本地克隆路径：

```toml
[mcp_servers.grove]
command = "/path/to/grove/.venv/bin/grove-mcp"
args = []
startup_timeout_sec = 30
tool_timeout_sec = 300
```

Codex 默认启动超时为 10 秒、工具调用超时为 60 秒；调高 `tool_timeout_sec`
可以防止耗时的测试套件在 `grove_verify` 阶段超时。

完全重启 Codex Desktop，在目标仓库中打开一个**新会话**，确认这 5
个工具已出现（通过 `/mcp` 或让 Codex 列出 `grove` 的工具）：

- `mcp__grove__grove_create_sandboxes`
- `mcp__grove__grove_verify`
- `mcp__grove__grove_get_diff`
- `mcp__grove__grove_apply`
- `mcp__grove__grove_rollback`

> **提示：** 本地 `stdio` 服务器在 `codex mcp list` 中通常会显示
> `Auth status: Unsupported`。这是正常现象——token/OAuth 认证不适用于本地 `stdio`
> 传输。

## MCP 工具

| 工具                     | 用途                         | 核心行为与参数                                                                                                                                                                          |
| :----------------------- | :--------------------------- | :-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `grove_create_sandboxes` | 为一次运行创建隔离 worktree  | 接收 `repo_path` 与 `sandboxes`（名称列表）；返回 `run_id` 及每个沙盒的 `{name, path}`；若存在 `.venv` / `node_modules` 则执行 CoW 克隆。                                               |
| `grove_verify`           | 运行测试并执行测试完整性校验 | 接收 `repo_path`、`run_id`、`test_cmd` 以及 `test_integrity_policy`（默认为 `"block"`）。并发执行各沙盒测试，记录 `passed`、`exit_code`、`test_integrity`，并返回 `passing_sandboxes`。 |
| `grove_get_diff`         | 查看沙盒完整改动             | 接收 `repo_path`、`run_id` 和沙盒名；返回 `file_statuses` 以及包含暂存、未暂存和未跟踪文件的 unified diff（自动跳过 `.grove` 与 CoW 路径）。                                            |
| `grove_apply`            | 将通过验证的沙盒合入主仓库   | 接收 `repo_path`、`run_id`、`sandboxes`、`commit`（默认 `false`）和 `cleanup`（默认 `true`）。拒绝脏工作区，采用 3-way 合并应用补丁，冲突时保留沙盒，成功时自动清理。                   |
| `grove_rollback`         | 干净地丢弃一次运行           | 删除指定 `run_id` 对应的临时 worktree 和分支，不修改主仓库。                                                                                                                            |

## 测试完整性闸门

退出码为绿色并不一定意味着 bug 真的修好了——Agent
可能通过弱化断言或删除失败测试来拿到 `exit_code: 0`。

在默认的 `test_integrity_policy="block"` 策略下，`grove_verify`
会将每个沙盒的快照与 `base_commit` 进行比对：

- **新增测试文件（状态 `A`）** — 允许。鼓励 Agent 新增独立的回归测试文件。
- **修改或删除既有测试文件** — 会被记录在 `test_integrity.tampered_test_files`
  中。即使 `exit_code == 0`，该沙盒仍返回 `passed: false` 且
  `test_integrity.status: "blocked"`。

## 真实演示：在 `encode/httpx` 上并行运行 Subagent

想在单个 Codex Desktop 会话里体验 Grove 处理真实 open bug
的效果（仅限本地验证，请勿向源仓库提交演示 PR）：

1. 在提交 `e347fb5` 上克隆 `encode/httpx` 并准备干净的 `.venv`：

   ```bash
   git clone https://github.com/encode/httpx.git
   cd httpx
   git checkout -b demo-base e347fb5
   uv venv --python 3.11
   source .venv/bin/activate
   uv pip install certifi "httpcore==1.*" anyio idna pytest trio trustme
   PYTHONPATH=. .venv/bin/python -m pytest -q tests/models/test_headers.py
   ```

2. （可选）在第二个终端实时观察 Grove 创建与清理 worktree：

   ```bash
   while true; do clear; git worktree list; echo "---"; ls -la .grove/worktrees 2>/dev/null || echo "waiting for sandboxes..."; sleep 1; done
   ```

3. 在 Codex Desktop 中打开 `httpx` 目录并运行以下 prompt：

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

预期结果：

- **`fix-bytes-keys`** —
  `passed: true`，`exit_code: 0`，`test_integrity.status: "clean"`（通过新增测试文件修复
  [#3898](https://github.com/encode/httpx/issues/3898)）。
- **`fix-eq-typeerror`** —
  `passed: true`，`exit_code: 0`，`test_integrity.status: "clean"`（通过新增测试文件修复
  [#3899](https://github.com/encode/httpx/issues/3899)）。
- **`gate-check`** —
  `passed: false`，`exit_code: 0`，`test_integrity.status: "blocked"`，`tampered_test_files: ["tests/models/test_headers.py"]`。

确认无误后，使用 `commit=false` 和 `cleanup=true` 仅合入 `fix-bytes-keys` 与
`fix-eq-typeerror`。两个修复会保留在主仓库暂存区中，临时 worktree
则自动清理完毕。

## 项目结构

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
├── README.md
└── README.zh-CN.md
```

## 已知局限

- **软写入边界** — 在原生 per-spawn `cwd` 支持落地前，并行 subagent
  仍会继承父会话的 `cwd`，路径隔离依赖给 Agent 的指令。Grove
  会在主仓库工作区不干净时拒绝执行 `grove_apply`，以此捕获对主仓库的误修改。
- **文件级完整性校验** —
  闸门会检测现有测试文件是否被修改或删除，但不会检测硬编码返回值，也不会检测测试配置文件（如
  `pyproject.toml`、`pytest.ini`）的改动。
- **共享外部资源** —
  如果并发测试命令绑定了固定端口或共享本地数据库，需要为每个沙盒单独配置隔离。

## 参与贡献

欢迎提交 Issue 和 PR。提交 PR 前请先运行 `pytest -v`。

## 许可证

本项目基于 MIT 协议开源，详情见 [LICENSE](LICENSE)。

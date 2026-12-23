# 多 Claude Code 会话接入与会话看板

> 面向目标：同时运行 **100 个 Claude Code 会话各自干活**，并在平台看板看到每个会话的进度。
> 本文记录审查结论、改造后的架构、接入方式、容量评估与验证证据。

## 1. 审查结论（改造前 → 改造后）

改造前平台**不能**完整支撑「100 个 Claude Code 会话 + 会话级进度看板」，缺口：

| 能力 | 改造前 | 改造后 |
| --- | --- | --- |
| 会话级数据模型 | 无（`AgentSession` 是 900s 运行时鉴权令牌，不是会话） | `client_sessions` + `client_session_events`（迁移 000043） |
| 会话级 API | 无 | `/todo-for-ai/api/v1/client-sessions`（register/heartbeat/progress/end/list/detail/clients） |
| 多会话身份区分 | MCP 只带用户 API Token，无法区分同一用户的 100 个会话 | `session_key`（Claude Code `session_id`）+ `user_id` 唯一约束 |
| 自动进度上报 | 无，依赖 Agent 主动调工具 | Claude Code hooks 8 事件自动上报，fail-open |
| 会话看板页 | 无 | 前端 `/todo-for-ai/pages/client-sessions`（导航「会话看板」） |
| 客户端接入逻辑 | 散落在 `agent-runtime` | 独立仓库 `todo-for-ai/agent-clients` 接口层 + 适配器 |
| 本机 CLI 会话管理 | 无 | Nova CLI（`personal-agent-client`）：`nova agents list/attach` 聚合本机 `claude agents` 与平台会话，支持人工接管/交还自动 |

仍存在的容量/部署前提（非代码缺失，属部署配置）：

- **生产必须用 MySQL**（SQLite 并发写会锁库）；
- 托管 100 个会话时 `orchestration.max_concurrent_agents` 设为 `0`（不限）或 `>=100`（默认 5 只是编排上限）；
- 多 worker 部署时 SocketIO 需要 Redis message queue，DB 连接池按 worker 数调整；
- 事件表建议定期清理/归档（如保留 7 天）。

## 2. 架构分层

```
Claude Code / Codex / OpenCode / Cursor / 自定义 CLI
        │  hooks / CLI 输出 / MCP 配置
        ▼
todo-for-ai/agent-clients（独立仓库，零依赖 stdlib）
  contracts.py   ClientAdapter / StreamParser / SessionReporter / SessionDescriptor / ProgressEvent
  registry.py    适配器注册与别名归一化
  adapters/      claude_code / codex / opencode / cursor / custom
  reporter.py    HttpSessionReporter（urllib，fail-open）
  hooks/         claude_code.py（8 事件 → /client-sessions）
  process.py     进程包装器（合并 settings、注入 hooks/env、心跳、收尾写 metadata）
  cli.py         `agent-clients run` / `doctor` CLI
        │  HTTP（Bearer API Token / AgentSession 令牌 / JWT）
        ▼
todo-for-ai-api-server
  models/client_session.py   ClientSession / ClientSessionEvent / effective_state
  api/client_sessions.py     /todo-for-ai/api/v1/client-sessions
  migrations/add_client_sessions.py + versions/20261223_000043_add_client_sessions.py
        │
        ▼
todo-for-ai-webpage
  src/pages/ClientSessions.tsx  会话看板（统计、筛选、进度、事件详情、5s 轮询）
```

宿主 `agent-runtime` 通过 vendored wheel（`vendor/agent_clients-0.2.0-py3-none-any.whl`）
调用适配器构造 `claude -p` 参数、解析 stream-json、合并 hooks settings，不再维护两份 Claude 逻辑。

## 3. Claude Code 接入方式

> 一页看懂三种接入方式与配置模型：见 [CLAUDE_CODE_INTEGRATION_DESIGN.md](CLAUDE_CODE_INTEGRATION_DESIGN.md)。

**推荐路径（一次配置 + 一条命令）**：

```bash
export TODO_API_TOKEN=<你的 API Token>
agent-clients setup --base-url http://127.0.0.1:50110/todo-for-ai/api/v1
# 之后二选一：
agent-clients run --prompt "修复登录超时" --task-id 12 --project-id 3   # 包装器托管
claude                                                                  # 普通启动（hooks 已装）
```

`setup` 写入 0600 配置文件（`~/.config/agent-clients/config.json`，项目级可 `--scope project`
写 `.agent-clients.json`）、把 hooks 合并进 `~/.claude/settings.json`（备份 `.bak`）并自检。
优先级：命令行 > 环境变量 > 配置文件；hooks 与 reporter 都会回退读配置文件，因此普通
`claude` 无需每次 export。看板进度不依赖 MCP，只有需要读写平台任务时才配 MCP。

### 3.1 配置 MCP（任务读写，可选）

```bash
claude mcp add todo-for-ai \
  --env TODO_API_TOKEN=<你的 API Token> \
  --env TODO_API_BASE_URL=http://127.0.0.1:50110/todo-for-ai/api/v1 \
  --env TODO_MCP_TOOLSET=standard \
  -- npx -y @todo-for-ai/mcp
```

### 3.2 手动配置 hooks（等价于 `agent-clients setup` / `hooks install`）

通常不需要手写：`agent-clients setup` 或 `agent-clients run` 会自动生成并合并。
若需手工配置，`agent_clients` 安装到 Claude Code 可见的 Python 环境（或通过 `PYTHONPATH`
指向 `agent-clients/src`），在 `~/.claude/settings.json` 或项目 `.claude/settings.json` 写入：

```json
{
  "hooks": {
    "SessionStart":     [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "UserPromptSubmit": [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "PreToolUse":       [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "PostToolUse":      [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "Stop":             [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "SubagentStop":     [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "Notification":     [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }],
    "SessionEnd":       [{ "hooks": [{ "type": "command", "command": "python3 -m agent_clients.hooks.claude_code", "timeout": 10 }] }]
  }
}
```

启动 Claude Code 时提供环境变量（若已执行 `agent-clients setup` 写入配置文件，则 `TODO_API_BASE_URL` / 令牌可省略）：

| 变量 | 说明 |
| --- | --- |
| `TODO_API_BASE_URL` | 平台 API 根地址（含 `/todo-for-ai/api/v1`） |
| `TODO_API_TOKEN` | 用户 API Token（也兼容 `TODO4AI_` 前缀） |
| `TODO_TASK_ID` / `TODO_PROJECT_ID` | 可选，把会话关联到任务/项目（会做归属校验） |
| `TODO_SESSION_TITLE` | 可选，看板显示标题（默认取 cwd basename） |
| `TODO_CLIENT_SESSION_REPORT=0` | 可选，关闭上报 |

事件映射：`SessionStart` → register；`UserPromptSubmit` → prompt 事件；`PreToolUse/PostToolUse`
→ tool_use/tool_result 事件；`Stop/SubagentStop` → idle/等待；`SessionEnd` → completed/failed。
所有 hook 失败都返回 0（fail-open），不会阻塞 Claude Code。

### 3.3 查看进度

打开前端「会话看板」：`/todo-for-ai/pages/client-sessions`。每 5 秒轮询列表；
行点击打开 Drawer 看事件流。非终态会话超过 90 秒无心跳（`REMOTE_ONLINE_WINDOW_SECONDS`）
派生为 `stale`（失联），统计条单独计数。

### 3.4 进程接入（`agent-clients run` / Python API）

直接把 Claude Code 作为被包装的进程启动，由 `agent_clients.process` 统一完成 hooks 注入、
环境变量、心跳、输出解析、超时/信号与退出收尾，宿主无需手写 settings 或 hook 命令：

```bash
TODO_API_BASE_URL=http://127.0.0.1:50110/todo-for-ai/api/v1 \
TODO_API_TOKEN_FILE=/run/todo4ai/token \
agent-clients run --prompt "修复登录超时" \
  --task-id 123 --project-id 45 --title "修复登录超时" --json
```

- **临时 settings 合并**：在系统/用户 settings 基础上写入 8 个 hooks（`merge_settings`），
  通过 `claude --settings <tmpfile>` 传入；若已配置 `agent_clients` hooks 则不重复注入
  （`hooks_already_configured`）；进程结束清理临时文件。
- **环境注入**：`TODO_API_BASE_URL`、`TODO_API_TOKEN`（或 `TODO_API_TOKEN_FILE` 路径）、
  `TODO_TASK_ID`、`TODO_PROJECT_ID`、`TODO_SESSION_TITLE`、`TODO_CLIENT_HOST`、
  `TODO_CLIENT_SESSION_REPORT=1`、`PYTHONPATH`（包含 `agent_clients` 源码/安装路径）。
- **令牌文件**：`TODO_API_TOKEN_FILE` 支持短时令牌（0600，降权场景自动放宽到 0644 供子进程读取），
  由宿主轮换写入，避免把长期 API Token 放进命令行/环境。
- **交互式模式**：子进程不解析 stream-json 时，通过 hook 写出的
  `TODO_CLIENT_SESSION_KEY_FILE` 关联真实 Claude Code `session_id`；进程包装器记录
  PID / host / parent_session_key。
- **退出收尾**：无论正常退出、超时还是被信号终止，都调用 `/end` 写入终态及 metadata
  （`exit_code`、`duration_ms`、`usage`、`num_turns`、`transcript_path`、`is_error`、
  `timed_out`、`cancelled`、`host`、`pid`、`process_managed`）；先发一次 heartbeat 探测，
  避免把已结束的会话复活。
- **自检**：`agent-clients doctor` 输出 hooks/settings/环境变量/连通性诊断。
- 详细参数、Python API（`run_claude_process` / `ProcessOptions` / `ProcessResult`）与
  宿主嵌入方式见 `agent-clients/docs/PROCESS.md`。

### 3.5 agent-runtime 托管接入

`agent-runtime` 执行 `engine=claude` 的 CLI 任务时自动走进程接入：

- `TaskExecutor` 用平台 `ags_` **AgentSession 令牌**写临时令牌文件（0600），每 60s 后台
  刷新；任务结束删除令牌文件与临时 settings，不把用户 API Token 交给子进程。
- `CLIEngineRunner` 把预算闸门 settings 与 client-sessions hooks 合并后以 `--settings` 传入，
  并注入 `TODO_*` 环境与 vendored `agent_clients` 的 `PYTHONPATH`。
- 退出后 `_finalize_claude_session` 调 `/end` 写终态与 metadata（含 `exit_code`、
  `duration_ms`、`usage`、`num_turns`、`transcript_path`、`is_error`、`timed_out`、
  `cancelled`）；`--json` 模式下子进程回显走 stderr，stdout 保持纯结果 JSON。
- api-server `/client-sessions` 新增 AgentSession 鉴权：`Authorization: Bearer ags_...`
  校验令牌有效且 Agent 为 active，按 Agent 所有者归属用户（`owner_id` 回退
  `creator_user_id`），被吊销/停用则拒绝；API Token 与 JWT 仍照常支持。

## 4. 平台 API 摘要

前缀 `/todo-for-ai/api/v1/client-sessions`，全部需 `Authorization: Bearer <API Token / AgentSession 令牌（ags_）或 JWT>`，
数据按当前用户隔离（AgentSession 令牌归属其 Agent 所有者）：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/register` | 注册/更新会话（`user_id + session_key` upsert） |
| POST | `/{session_key}/heartbeat` | 心跳，刷新 `last_heartbeat_at` |
| POST | `/{session_key}/progress` | 写进度事件并更新会话进度/状态 |
| POST | `/{session_key}/end` | 结束会话（completed/failed/stopped） |
| GET | `` | 列表，支持 `state`/`client`/`task_id`/`project_id`/`include_ended`/`active_only`/`limit`/`offset` |
| GET | `/{session_key}` | 详情 + 最近事件 |
| GET | `/clients` | 客户端目录（来自 `agent_clients` 内置适配器） |
| GET/POST | `/{session_key}/commands` | 平台下发/领取控制指令（`message`/`interrupt`/`stop`/`resume`/`takeover`/`handback`/`budget`） |
| GET | `/{session_key}/events` | 事件流增量拉取（`after_id`） |
| POST | `/{session_key}/commands/<id>/ack` | runner 回报指令执行结果（`delivered`/`done`/`failed`/`ignored`） |

完整请求体与状态语义见 `agent-clients/docs/API.md`。

### 4.1 Nova CLI：本机会话管理与人工接管（人机协同）

`nova`（Rust 二进制，`personal-agent-client` 仓库）作为 `$PATH` 级 CLI，在任意 git 仓库目录内：

```bash
nova agents list            # 当前仓库运行中的 Claude Code 会话（本机 + 平台）
nova list                   # 顶层别名
nova agents attach <target> # 进入会话（本机 background → claude attach；平台 → 交互接管）
nova agents takeover <t>    # 仅切人类接管
nova agents handback <t>    # 仅交还自动模式
```

- `target` 支持会话名称、PID、Claude `sessionId`、平台 `session_key`；当前仓库找不到时会提示并从全部会话回退匹配。
- 平台会话进入 attach 后默认自动下发 `takeover`（`--no-takeover` 跳过），暂停 runner 的
  `--keep-working` 自动续跑；交互内 `/handback` 交还自动模式，`/interrupt`、`/stop`、
  `/budget`、`/status`、`/detach` 及普通消息分别映射到对应控制指令。
- runner 心跳 metadata 暴露 `human_takeover` 与 `control_mode`（`auto` / `human` / `manual`），
  Nova 列表与网页会话看板据此提示当前是自动运行还是人类接管。
- 后续扩展 Codex 等 agent 时，在 `nova-core/src/agents.rs` 增加对应发现适配即可，平台侧指令协议不变。

## 5. 容量评估（100 会话）

- **写入量**：每个 hook 事件 1 次 HTTP POST（超时 2s、fail-open）。100 个活跃会话按平均
  每 3 秒 1 次事件约 33 req/s；Flask + MySQL 单机可承受。建议生产 gunicorn 多 worker +
  MySQL 连接池，避免 SQLite。
- **读取量**：看板 5s/次轮询，查询带 `(user_id, state)` 与 `(user_id, last_heartbeat_at)` 索引。
- **存储**：每个会话一行 `client_sessions`；事件行随工具调用增长，建议按时间清理/归档。
- **编排上限**：`orchestration.max_concurrent_agents` 默认 5，托管 100 会话需改为 `0` 或 `100`。
- **实测**：单测回归模拟 100 个会话的 register → heartbeat → progress → end → list
  （`todo-for-ai-api-server/tests/unit/api/test_client_sessions_api.py`），全部通过。
- **端到端**：本地 127.0.0.1 临时 Flask 实例 + 真实子进程运行 hooks（SessionStart →
  UserPromptSubmit → PreToolUse → PostToolUse → Stop → SessionEnd），列表与详情事件流正确落库。
- **进程接入 E2E**：本地 127.0.0.1 临时 Flask（SQLite）+ 真实 Task/Project/Agent，假 claude
  子进程从 `--settings` 调 hooks 并输出 stream-json，验证两条路径：
  1) `agent-runtime` 的 `CLIEngineRunner` 托管路径：会话 `completed`，metadata 含
     `exit_code/duration_ms/usage/num_turns/transcript_path/host`；
  2) `agent-clients run --json` 路径：会话 `completed`、`process_managed=true`、`pid>0`、`exit_code=0`。
  结果：`ALL_E2E_OK`。
- 未实际同时拉起 100 个真实 Claude Code 进程（涉及外部模型调用成本），属后续压测项。

## 6. 验证命令

```bash
# agent-clients
cd agent-clients && PYTHONPATH=src python3 -m pytest tests -q        # 47 passed

# api-server（使用上游 agent-clients 源码路径，避免安装 wheel）
cd todo-for-ai-api-server && \
  PYTHONPATH=/home/cc11001100/github/todo-for-ai/agent-clients/src python3 -m pytest \
  tests/unit/api/test_client_sessions_api.py -q --no-cov                # 11 passed

# agent-runtime（适配器委托相关）
cd agent-runtime && python3 -m pytest \
  tests/unit/test_cli_engines.py tests/unit/test_interactive_streaming.py \
  tests/unit/test_continuity.py tests/unit/test_task_executor.py \
  tests/unit/test_cli_engine_client_sessions.py -q --no-cov             # 82 passed, 1 skipped

# webpage
cd todo-for-ai-webpage && npx vitest run tests/unit/pages/clientSessions.test.tsx
npx tsc -p tsconfig.app.json --noEmit && npm run build

# Nova CLI（personal-agent-client）
cd personal-agent-client && cargo test --workspace
```

## 7. 后续建议

1. 生产环境执行迁移 `migrations/add_client_sessions.py`（MySQL）并配置连接池；
2. ~~给 Claude Code 宿主统一注入 hooks 配置~~（已由 `agent-clients run` 与 agent-runtime 自动合并 settings 完成）；
3. 事件表增加保留策略（定时任务清理 N 天前事件）；
4. 后续把看板轮询升级为 WebSocket 推送（多 worker 需 Redis message queue）；
5. 需要 100 并发实测时，在独立测试库上用压测脚本并发跑 100 个 hook 上报；
6. 若需更强隔离，把 runtime 子进程的令牌文件访问改为独立上报进程/网关代理（当前与子进程同用户可读，令牌短时有效且仅限 Agent/会话端点）；
7. 在真实 Claude Code 二进制上做一次 `agent-clients run` 交互式会话冒烟（当前 E2E 使用假 claude 验证协议与 hooks 链路）。

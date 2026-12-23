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
        │  HTTP（Bearer API Token / JWT）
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

宿主 `agent-runtime` 通过 vendored wheel（`vendor/agent_clients-0.1.0-py3-none-any.whl`）
调用适配器构造 `claude -p` 参数、解析 stream-json，不再维护两份 Claude 逻辑。

## 3. Claude Code 接入方式

### 3.1 配置 MCP（任务读写）

```bash
claude mcp add todo-for-ai \
  --env TODO_API_TOKEN=<你的 API Token> \
  --env TODO_API_BASE_URL=http://127.0.0.1:50110/todo-for-ai/api/v1 \
  --env TODO_MCP_TOOLSET=standard \
  -- npx -y @todo-for-ai/mcp
```

### 3.2 配置 hooks（会话进度上报）

`agent_clients` 安装到 Claude Code 可见的 Python 环境（或通过 `PYTHONPATH` 指向 `agent-clients/src`），
在 `~/.claude/settings.json` 或项目 `.claude/settings.json` 写入：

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

启动 Claude Code 时提供环境变量：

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

## 4. 平台 API 摘要

前缀 `/todo-for-ai/api/v1/client-sessions`，全部需 `Authorization: Bearer <API Token 或 JWT>`，
数据按当前用户隔离：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/register` | 注册/更新会话（`user_id + session_key` upsert） |
| POST | `/{session_key}/heartbeat` | 心跳，刷新 `last_heartbeat_at` |
| POST | `/{session_key}/progress` | 写进度事件并更新会话进度/状态 |
| POST | `/{session_key}/end` | 结束会话（completed/failed/stopped） |
| GET | `` | 列表，支持 `state`/`client`/`task_id`/`project_id`/`include_ended`/`active_only`/`limit`/`offset` |
| GET | `/{session_key}` | 详情 + 最近事件 |
| GET | `/clients` | 客户端目录（来自 `agent_clients` 内置适配器） |

完整请求体与状态语义见 `agent-clients/docs/API.md`。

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
  未实际同时拉起 100 个真实 Claude Code 进程（涉及外部模型调用成本），属后续压测项。

## 6. 验证命令

```bash
# agent-clients
cd agent-clients && PYTHONPATH=src python3 -m pytest tests -q        # 29 passed

# api-server（使用上游 agent-clients 源码路径，避免安装 wheel）
cd todo-for-ai-api-server && \
  PYTHONPATH=../agent-clients/src python3 -m pytest tests/unit/api/test_client_sessions_api.py -q --no-cov

# agent-runtime（适配器委托相关）
cd agent-runtime && python3 -m pytest \
  tests/unit/test_cli_engines.py tests/unit/test_interactive_streaming.py tests/unit/test_continuity.py -q --no-cov

# webpage
cd todo-for-ai-webpage && npx vitest run tests/unit/pages/clientSessions.test.tsx
npx tsc -p tsconfig.app.json --noEmit && npm run build
```

## 7. 后续建议

1. 生产环境执行迁移 `migrations/add_client_sessions.py`（MySQL）并配置连接池；
2. 给 Claude Code 宿主统一注入 hooks 配置（可在 agent-runtime 启动 Claude 时自动合并 settings）；
3. 事件表增加保留策略（定时任务清理 N 天前事件）；
4. 后续把看板轮询升级为 WebSocket 推送（多 worker 需 Redis message queue）；
5. 需要 100 并发实测时，在独立测试库上用压测脚本并发跑 100 个 hook 上报。

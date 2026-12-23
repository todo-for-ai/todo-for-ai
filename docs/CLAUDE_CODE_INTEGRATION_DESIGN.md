# Claude Code 接入设计（一页看懂）

> 目标：让「一个 Claude Code 会话出现在看板上」变成 **一次配置 + 一条命令**，
> 不再需要手工拼 8 个 hooks JSON、记一堆环境变量。

## 1. 先记住一件事

Claude Code 接入平台只有 **两件事**，互相独立：

| 事情 | 作用 | 需要你做什么 |
| --- | --- | --- |
| **会话上报** | 看板能看到这个会话在跑、在干什么、何时结束 | 执行一次 `agent-clients setup` |
| **任务读写**（可选） | Claude 通过 MCP 读任务、回写结果 | `claude mcp add todo-for-ai ...`（只有用平台任务时才配） |

看板进度**不依赖 MCP**：只要会话上报通了，即使 Claude 不调用任何任务工具，
看板也能看到它的启动、工具调用、空闲与结束。

## 2. 一张总图

```
┌─────────────────────────────────────────────────────────────┐
│ 你的启动方式（三选一）                                        │
│  A. agent-clients run [--prompt ...]   ← 推荐：包装器托管      │
│  B. 普通 claude                         ← setup 后直接可用      │
│  C. agent-runtime 托管 claude -p        ← 平台任务自动走这里    │
└───────────────┬─────────────────────────────────────────────┘
                │ 同一个会话层：agent_clients（零第三方依赖）
                ▼
   ┌───────────────────────────────────────────────┐
   │ 会话生命周期（session_key = Claude session_id）│
   │ register → heartbeat / progress → end         │
   │ 进度来自 hooks：SessionStart / PreToolUse /    │
   │ PostToolUse / Stop / SessionEnd …（自动生成）  │
   └───────────────────┬───────────────────────────┘
                       │ HTTP Bearer 令牌
                       │ （用户 API Token 或 runtime 的 ags_ 令牌）
                       ▼
   ┌───────────────────────────────────────────────┐
   │ api-server  /todo-for-ai/api/v1/client-sessions│
   │ MySQL/SQLite → 前端「会话看板」                │
   └───────────────────────────────────────────────┘
```

**所有接入方式共用同一套上报协议和同一条数据链路**，区别只在「谁负责把 hooks 配好、把进程管好」。

## 3. 三种启动方式（按场景选一个）

### 方式 A：`agent-clients run`（推荐，默认选它）

```bash
# 只做一次：写配置 + 安装 hooks + 自检
export TODO_API_TOKEN=<你的 API Token>          # 也可用 --token-file
agent-clients setup --base-url http://127.0.0.1:50110/todo-for-ai/api/v1

# 之后每次：无头任务
agent-clients run --prompt "修复登录超时" --task-id 12 --project-id 3

# 或者：交互式会话（退出时自动收尾看板会话）
agent-clients run --title "本地调试"
```

- 包装器会为**本次进程**生成临时 `--settings`（合并你的 settings 与 hooks），
  注入环境变量、记录 PID/主机、定时心跳、解析 `stream-json`、处理超时/信号，
  退出时统一写终态和退出码/耗时/usage 等 metadata。
- **不改动** `~/.claude/settings.json` 与工作树，进程结束清理临时文件。
- 适合脚本、批量任务、自建调度器，以及希望「一个命令就能被看板看见」的日常使用。

### 方式 B：普通 `claude`（`setup` 之后零包装）

```bash
agent-clients setup --base-url ... --api-token ...   # 只需一次
claude                                               # 直接启动，照常使用
```

- `setup` 把 hooks 合并进 `~/.claude/settings.json`（自动备份 `.bak`），并把
  `base_url` / 令牌写进 0600 配置文件。
- hooks 运行时按「环境变量 > 配置文件」读取平台地址和令牌，因此**不需要每次 export**。
- 适合一直用交互式 Claude Code、不想改启动习惯的场景。
- 注意：普通 `claude` 进程退出后没有包装器兜底，终态由 `SessionEnd` hook 上报；
  若进程被强杀，看板会在 90 秒无心跳后派生为 `stale`（失联）。

### 方式 C：agent-runtime 托管（平台任务自动）

平台下发 `engine=claude` 的任务时由 runtime 自动完成：

- runtime 用 AgentSession 令牌（`ags_`，900s 短期、后台每 60s 轮换）写临时令牌文件；
- 自动把预算闸门 settings 与 hooks 合并后传给 `claude --settings`；
- 退出后补一次 `/end` 写终态和 metadata；
- 不把用户 API Token 交给子进程，适合多租户/批量编排。

## 4. 配置与优先级（把「一堆环境变量」收进一个文件）

`agent-clients setup` / `init` 写入的配置（默认 `~/.config/agent-clients/config.json`，
项目级可用 `--scope project` 写 `.agent-clients.json`，权限 0600）：

```json
{
  "base_url": "http://127.0.0.1:50110/todo-for-ai/api/v1",
  "token": "…",                     // 或 "token_file": "/path/to/0600-token"
  "title": "默认会话标题",           // 可选
  "host": "dev-box",                // 可选
  "client": "claude_code"
}
```

优先级固定：**命令行参数 > 环境变量 > 配置文件**。令牌来源同理：
`--api-token` > `TODO_API_TOKEN` > `TODO_API_TOKEN_FILE` > 配置 `token` > 配置 `token_file`。
日志/终端只显示「已配置（长度 N）」，不打印令牌内容。

查找顺序：`AGENT_CLIENTS_CONFIG` 指定的文件 → 当前目录 `.agent-clients.json` →
`~/.config/agent-clients/config.json`。

### 环境变量现在只剩这些

| 变量 | 何时需要 |
| --- | --- |
| `TODO_API_BASE_URL` / `TODO_API_TOKEN`（或 `TODO_API_TOKEN_FILE`） | 不写配置文件时的临时覆盖 |
| `TODO_TASK_ID` / `TODO_PROJECT_ID` / `TODO_SESSION_TITLE` | 单次运行关联任务/项目/标题（`run` 也支持同名参数） |
| `TODO_CLIENT_SESSION_REPORT=0` | 临时关闭上报 |

其余 `TODO_CLIENT_HOST`、`TODO_CLIENT_SESSION_KEY_FILE`、`TODO_CLIENT_PARENT_SESSION_KEY`
等均由 `run` / runtime **内部注入**，使用者无需关心。

## 5. 一个会话的生命周期

```
启动 ──► register（running）──► heartbeat（15s/次）
                                  │
          hooks 事件：UserPromptSubmit / PreToolUse / PostToolUse
          → 写入进度事件（看板实时可见）
                                  │
结束 ──► end（completed / failed / stopped）
          附带 metadata：exit_code、duration_ms、usage、num_turns、
          transcript_path、timed_out、host、pid、process_managed…
```

- **会话标识**：`session_key` 就是 Claude Code 的 `session_id`；同一用户下唯一。
- **无头模式**：包装器解析 `stream-json` 的 `system/init` 行拿到 `session_id`。
- **交互式模式**：hook 把 `session_id` 写进内部临时文件（`TODO_CLIENT_SESSION_KEY_FILE`），
  包装器退出时读取——这是内部细节，使用者不接触。
- **失联判定**：非终态会话超过 90s 无心跳，看板显示 `stale`。
- **fail-open**：hooks 与上报的任何失败都返回 0，绝不阻塞 Claude Code。

## 6. 安全边界

- 令牌不写命令行参数（推荐用环境变量或 `--token-file`）、不写日志、不写进 settings。
- 配置文件权限 0600；临时 settings 与 session-key 文件放 `0700` 私有临时目录，退出即删。
- runtime 子进程与 hooks 同用户，令牌文件对子进程可读；`ags_` 令牌短时有效且仅限
  Agent/会话端点。更强隔离方案是独立上报进程或网关代理（后续演进）。
- 所有上报请求只发往配置的平台地址，失败静默；不会外发到第三方。

## 7. 落地状态与后续

> 形态决策（为什么由本机 runtime 承担 wrapper、Personal Agent 做编排、Nova 做客户端壳，
> 而不是另写 Rust wrapper 或内嵌平台 Personal Agent 服务）见
> [本机 Claude Code 接入形态决策](./CLAUDE_CODE_WRAPPER_ARCHITECTURE.md)。

已完成：

- `agent-clients setup` / `init` 统一配置（0600）、hooks 安装、doctor 自检；
- `agent-clients run` 包装器（临时 settings 合并、环境注入、心跳、超时/信号、收尾 metadata）；
- hooks 与 reporter 支持配置文件回退（普通 `claude` 无需 export）；
- api-server 支持 API Token / `ags_` AgentSession 令牌 / JWT 三种鉴权；
- agent-runtime 托管接入（令牌文件轮换、settings 合并、终态补写）；
- 看板详情展示 PID、主机、退出码、耗时、轮次、用量、超时标记。

后续建议：

1. 在真实 Claude Code 二进制上做一次 `agent-clients setup` + `run` 交互式冒烟；
2. 100 并发压测（独立测试库，脚本并发上报）；
3. 需要更强隔离时引入独立上报进程/网关代理；
4. 看板轮询升级为 WebSocket 推送（多 worker 配 Redis message queue）。

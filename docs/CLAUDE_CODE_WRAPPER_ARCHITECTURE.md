# 本机 Claude Code 接入形态决策：Rust wrapper 还是 Personal Agent 内嵌

> 决策日期：2026-12-23
> 状态：**已采纳（推荐方案 C）**
> 关联文档：[Claude Code 接入设计](./CLAUDE_CODE_INTEGRATION_DESIGN.md)、
> [多 Claude Code 会话接入](./CLIENT_SESSIONS.md)、
> [Personal Agent](./PERSONAL_AGENT.md)、[架构与职责边界](./ARCHITECTURE.md)

## 1. 问题

本机 Claude Code 的 7×24 长驻、预算控制、平台查看与接管，已经有一套可工作的实现
（`agent-clients` + `agent-runtime` 的 `todo4ai-claude-session`，Python）。
现在要决定：这部分「本机包装/集成」逻辑应该：

- **A. 单独做一个 Rust 编写的客户端工具**（新的 wrapper 二进制，或并入 Nova）；
- **B. 内嵌到 Personal Agent**；
- 还是维持/调整现有分层。

这里的「Personal Agent」有三个不同实体，必须先分清，否则结论会被混淆：

| 名字 | 位置 | 实际职责 |
| --- | --- | --- |
| 平台 Personal Agent 服务 | `personal-agent-backend`（契约/实现库，由 api-server 托管） | 对话、记忆、私信、任务委托、摘要；运行在**平台侧** |
| 本地 Personal Agent 运行时 | `agent-runtime` daemon 的 `PersonalAgentRuntime` | 本机执行代理：拉任务、注入个人代理上下文、运行 Claude Code |
| Nova 客户端 | `personal-agent-client`（Rust CLI + Tauri GUI） | 用户侧的聊天/推送客户端，只调用平台 REST |

**关键事实：Claude Code 进程在用户本机，只有本机进程能管理它。** 平台侧的
Personal Agent 服务、Web 看板都无法直接 spawn/停止/注入本机进程；它们只能通过
`/client-sessions` 控制面观察状态并排队指令。

## 2. 现状盘点（代码是事实源）

| 能力 | 已有实现 | 位置与规模 |
| --- | --- | --- |
| 多客户端适配契约（Claude Code / Codex / OpenCode / Cursor / Custom） | `agent-clients` Python 库（零第三方依赖） | `agent-clients/src/agent_clients/`，约 3.9k 行 |
| 进程包装（临时 `--settings` 合并 8 个 hooks、环境注入、PID/心跳、超时/信号、终态 metadata） | `agent-clients` `process.py` + CLI `agent-clients run` | `process.py` 971 行，`cli.py` 439 行 |
| 长驻多轮 / 预算（时间、Token、费用）/ 平台指令接管 / 状态恢复 | `agent-runtime` `claude_session_runner.py` | 1683 行，另加事件/平台客户端 341 行 |
| 即时预算闸门 | Claude `PreToolUse` / `Stop` hook + 本地预算文件 | 随 runner 生成，fail-open 不阻塞 Claude 主流程 |
| 会话控制面（register / heartbeat / events / commands / ack / 预算） | api-server `/todo-for-ai/api/v1/client-sessions` | 平台唯一权威状态源，Web「会话」页已接入 |
| 本地 Personal Agent 运行时 | `agent-runtime` daemon：`PersonalAgentRuntime` 轮询收件箱、注入 persona/记忆/私信 | 已接入任务执行器（`src/runtime/personal_agent_runtime.py`） |
| Nova Rust 客户端 | `personal-agent-client`：`nova-core` + `nova-cli` + `nova-gui` | 约 3.1k 行 Rust；只覆盖登录、会话聊天、SSE、`watch`、记忆/人格/简报 |

Nova 目前**没有**任何本机进程管理、`/client-sessions` 控制面调用、hooks 生成、
stream-json 解析、预算累计或状态恢复代码（在 `crates/` 中搜索无相关实现）。

## 3. 三个方案对比

| 维度 | A. 独立 Rust wrapper | B. 内嵌 Personal Agent | C. 本地 runtime 为执行宿主，Personal Agent 做编排，Nova 做客户端壳（推荐） |
| --- | --- | --- | --- |
| 代码复用 | 差：需重写 stream-json、settings 合并、hooks、预算累计（`total_cost_usd` 增量基线）、指令轮询、信号/恢复 | 若指平台服务：无法执行本机进程；若指本地 daemon：可复用 | 直接复用已验证的 `agent-clients` + `todo4ai-claude-session` |
| 架构边界 | 新增第二个执行内核，长期双实现漂移 | 云侧服务持本机进程权限，跨机/多租户安全边界错误 | 业务状态机与权限留在 api-server；本机只做进程执行；Personal Agent 只做对话与编排 |
| 7×24 运行 | 若挂在 Nova GUI 上，关窗口/登出会中断；需另做 headless 守护 | 平台侧不具备本机进程能力 | 现有 CLI/daemon 天然 headless，可配 systemd/计划任务 |
| 分发成本 | 单二进制、无 Python 依赖（唯一实质优势） | — | 需要 Python 运行时；但目标开发机本就有 Python，Nova/agent-runtime 生态也依赖 Python |
| 交付周期 | 高（几个千行核心逻辑 + 回归） | 中高且方向错误 | 低：已有实现可立即用；后续只补交互层 |
| 结论 | 暂不做；保留为分发需求触发时的演进方向 | 不做（平台侧内嵌）；本地 daemon 内聚可接受 | **采用** |

### 3.1 为什么不现在做 Rust wrapper

- 现有 Python 实现已经过单测、E2E 与真实链路验证，覆盖了最易出错的部分：
  - Claude `total_cost_usd` 是会话累计值，runner 需按差值累计并持久化基线（`--resume` 也不能重复计费）；
  - 预算超限要同时经过轮次级检查 + `PreToolUse` hook 即时拦截；
  - 子进程环境白名单（不把平台 token / 其他 `CLAUDE_*` 会话变量带给 Claude）；
  - 指令状态机（message/interrupt/stop/resume/budget + ack）与崩溃后续跑。
- 重写成 Rust 不会带来用户可感知的功能提升，反而产生两套语义需要同步维护；
  一旦行为漂移，平台看板/预算/接管都会出现「同一个会话两种状态」的故障。
- Rust 的真正价值在**客户端体验**（Nova 毫秒级 CLI 启动、GUI、SSE 推送、跨平台单文件安装），
  不需要通过重写 wrapper 才能获得。

### 3.2 为什么不内嵌平台 Personal Agent 服务

- `personal-agent-backend` 是平台侧契约与实现库（Flask + SQLAlchemy 宿主适配），
  运行在 api-server 进程里，无法操作用户电脑上的 Claude Code 进程。
- 把进程管理放进平台服务会破坏 [`ARCHITECTURE.md`](./ARCHITECTURE.md) 的边界：
  客户端执行细节不应回流到业务服务，且会引入跨机命令执行与多租户隔离风险。
- Personal Agent 的对话工具（chat tools）可以由宿主注入，但工具动作应通过平台 REST
  操作 `/client-sessions`，不直接接触本机进程。

## 4. 推荐架构（方案 C）

```
┌────────────────────────── 平台侧（权威状态 / 鉴权 / 审计） ──────────────────────────┐
│  api-server                                                                         │
│   ├─ Personal Agent（personal-agent-backend）：对话 / 记忆 / 委托 / 摘要 / 工具面      │
│   └─ /client-sessions 控制面：会话注册、事件、指令队列、预算上限、鉴权（API Token /     │
│      ags_ AgentSession / JWT）                                                        │
│  webpage「会话」看板（查看 / 发消息 / 中断 / 预算）                                     │
└───────────────▲─────────────────────────────────────────────▲──────────────────────┘
                │ REST（Bearer 令牌，fail-open 上报）            │ REST
┌───────────────┴──────────────── 本机（唯一执行宿主） ────────┴──────────────────────┐
│  agent-runtime（Python）                                                             │
│   ├─ 本地 Personal Agent 宿主：PersonalAgentRuntime（收件箱/记忆/persona 注入）        │
│   ├─ 任务执行：CLIEngineRunner（任务级 claude -p）                                     │
│   └─ 长驻会话：todo4ai-claude-session / claude_session_runner（stream-json、预算闸门、   │
│      指令轮询、状态恢复）  ← 复用 agent-clients（适配器/hooks/process）                  │
└─────────────────────────────────────────────────────────────────────────────────────┘
                ▲ 本地启动 / 状态 / 日志（未来：本地 IPC 或子进程）     ▲ REST（聊天/看板）
┌───────────────┴─────────────────────────────────────────────┴──────────────────────┐
│  Nova（personal-agent-client，Rust CLI + GUI）：聊天、推送、查看/接管会话、启动本地宿主壳 │
└─────────────────────────────────────────────────────────────────────────────────────┘
```

### 4.1 职责矩阵

| 能力 | 唯一归属 |
| --- | --- |
| 会话状态机、权限、预算权威值、指令排队、审计 | api-server `/client-sessions` |
| 对话、记忆、委托、摘要、个人代理工具面 | `personal-agent-backend` + api-server host |
| Claude 进程生命周期、stream-json 解析、settings/hooks 合并、`PreToolUse` 预算闸门、本地状态恢复 | `agent-runtime` 长驻 runner + `agent-clients` |
| 任务执行、本机 Personal Agent 上下文注入、令牌轮换 | `agent-runtime` daemon |
| 会话看板 UI | `todo-for-ai-webpage` |
| 聊天/推送/会话查看接管/本地宿主启动壳 | `personal-agent-client`（Nova） |

### 4.2 如何理解「内嵌到 Personal Agent」

- **不要**内嵌到平台服务 `personal-agent-backend`。
- **可以且推荐**内聚到本机 Personal Agent 宿主（`agent-runtime`）：
  `todo4ai-claude-session` 与 `PersonalAgentRuntime` 本就在同一仓库，后续可作为
  `agent-runtime` 的受管会话模式（共享配置、令牌刷新、心跳、个人代理记忆/收件箱上下文），
  对外仍只通过 `/client-sessions` 控制面交互。
- **Nova** 是用户看见和操作 Personal Agent 的窗口，也是启动/守护本地宿主的最自然入口，
  但它只做「壳」：调用 REST 与启动子进程，不复制 wrapper 内核。

## 5. 演进路线

### P0（本次决策，已完成）

- 固化边界：本机 Claude Code wrapper 的唯一实现是 `agent-clients` + `agent-runtime`；
  平台 Personal Agent 不持进程；Nova 不重写内核。
- 更新相关文档与架构说明的链接（见本文件与 `CLAUDE_CODE_INTEGRATION_DESIGN.md`）。

### P1（后续增量，按需实现）

1. **Personal Agent 工具面**（api-server host 注入，调用平台内部服务 / REST）：
   - `list_my_client_sessions`：查看当前用户的活动/历史会话与预算状态；
   - `send_client_session_command`：向指定会话下发 `message` / `interrupt` / `budget` / `stop`；
   - `get_client_session_detail`：读取时间线、用量与最新事件。
   - 复用现有权限规则与指令队列，**不新增业务规则副本**。
2. **Nova 会话视图与启动壳**：
   - `nova-core` 增加 `/client-sessions` API 客户端；
   - CLI/GUI 增加会话列表/详情/发送指令/预算展示；
   - 可选 `nova local ...`：启动/停止/查看 `agent-runtime` 长驻会话（子进程管理、日志透传、令牌文件权限 0600），
     内核仍由 `todo4ai-claude-session` 执行。
3. **agent-runtime 本地入口收拢**：
   - 将长驻会话作为 `agent-runtime` 的一等命令/受管模式（统一配置、令牌轮换、日志与退出码），
     减少用户分别理解两个 CLI 的负担。

### P2（仅当触发条件成立时才做 Rust 内核迁移）

触发条件（满足任一）：

- 目标用户机器**无法/不适合安装 Python**，且要求单个可执行文件安装（Windows/macOS 分发硬指标）；
- Nova 桌面安装包需要内置「一键 7×24 本机代理」，Python 打包体积、签名或系统兼容成本不可接受；
- 现有 runner 在真实负载下出现 Python 无法解决的性能/资源问题（目前未见证据）。

迁移原则：以 `agent-clients` 的 `contracts.py` 与 `/client-sessions` HTTP 契约为冻结规格，
新建 Rust crate（例如 `nova-local` 或独立 `todo4ai-agent`）实现同一协议；钩子/预算闸门
作为同一二进制的子命令；迁移完成后**下线对应的 Python 实现**，不长期保留两套内核。
迁移前需补齐契约对拍测试与真实 Claude Code E2E。

## 6. 验证与依据

- `agent-clients`：`pytest` 47 passed（含 `process.py` 包装、hooks、配置、CLI）。
- `agent-runtime`：`test_claude_session_runner.py` + `test_claude_session_events.py` 35 passed；
  hooks E2E 已验证（见 [`CLIENT_SESSIONS.md`](./CLIENT_SESSIONS.md)）。
- `personal-agent-client`：`cargo test --workspace` 23 passed（`nova-core` 20 + CLI 输出契约 3；
  已有聊天/推送能力）；代码检索确认无 `/client-sessions`、无进程管理、无 hooks/预算逻辑。
- 本次只做架构决策与文档，不改动业务代码与线上配置；后续 P1 按各仓库 worktree → dev → main
  流程逐个落地并补测试。

## 7. 决策摘要（一句话）

> **现在不要单独写 Rust wrapper，也不要把进程管理内嵌到平台 Personal Agent；
> 本机 Claude Code 由 `agent-runtime` + `agent-clients` 作为唯一执行宿主，
> Personal Agent 通过 `/client-sessions` 控制面编排会话，Nova Rust 客户端负责呈现、接管与启动壳；
> 只有在「无 Python 单二进制分发」成为硬需求时，才按冻结契约把内核迁到 Rust。**

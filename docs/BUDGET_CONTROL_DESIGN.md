# 预算控制设计（Budget Control v2 提案）

> 状态：设计稿（2026-12-15）。目标仓库：`todo-for-ai-api-server` / `agent-runtime` /
> `todo-for-ai-mcp` / `todo-for-ai-webpage`。
>
> 一句话结论：**现有「任务预算」只是写给 Agent 看的一段提示，没有任何执行面强制；
> 要让它真的生效，必须把预算做成「上限（硬、执行面强制）+ 下限（软、交付标准）」的
> 统一模型，并在执行面布三道闸：prompt（软）→ CLI 参数 / hook（硬，本地即时）→
> 平台租约通道（硬，最终兜底），全程遥测闭环。**
>
> 但「三道闸」的强度取决于**计量权归谁**：Agent 自报的用量随时可以少报，本地 hook
> 也能被同一个 UID 下的 Agent 改掉。所以真正可被称作「保证」的只有一种设计——
> **把 LLM 流量收进平台网关，由服务端计量并切断**（§2.5 / §3.5 的 `metered` 等级）；
> 其余场景只能做到「即时强制 + 可检测 + 可问责」。本文档的全部机制都围绕这个分级展开，
> 并且要求**不做静默降级**：每个任务的强制等级都是可见字段。

---

## 0. 用户需求映射到预算维度

| 用户的原话 | 预算维度 | 方向 | 现状 |
|---|---|---|---|
| 最多执行多少分钟 | `time_seconds` 上限 | max，硬 | 仅 `on_overrun=stop` 时钳制 CLI 超时，`report` 策略完全不拦 |
| 最少执行多少分钟 | `time_seconds` 下限 | min，软 | **不存在** |
| 最多用多少 Token | `tokens` 上限 | max，硬 | 只是 prompt 里的一句话，无强制 |
| 最少用多少 Token | `tokens` 下限 | min，软 | **不存在** |
| （隐含）最多花多少钱 | `cost_usd` 上限 | max，硬 | 仅落库 `llm_call_metrics.cost_usd`，无预算 |
| （隐含）最多跑多少回合 | `turns` 上限 | max，硬 | runtime 已收到 `num_turns` 但丢弃 |
| （隐含）最少交付什么 | 用 DoD/证据，而不是烧 token | — | DoD 已有；下限应与它配合而不是替代它 |

「最少执行 X」的真实语义不是「必须烧掉 X」，而是**「别糊弄、别过早收工」**。
纯 token 下限会激励空转刷量，所以下限必须配「实质进展检查」（DoD/测试/产出文件），
默认只对研究型、长跑型任务开启。

---

## 1. 现状盘点（含缺口编号）

### 1.1 已经存在的四套预算，彼此不闭环

| # | 机制 | 位置 | 管什么 | 缺口 |
|---|---|---|---|---|
| A | 作用域硬上限 `budgets` 表 | `models/budget.py`、`services/budget_service.py` | workspace/agent/project × tokens/duration_minutes/concurrent × total/daily/weekly/monthly，超限**停止派发** + 审批事件 | **G5：用量口径对 runtime 基本无效**（见 1.2） |
| B | 任务级软预算 | `models/task.py:89-96`，`services/task_budget_service.py`，`api/tasks/routes_agent_budget.py` | `token_budget` / `time_budget_seconds` / `budget_policy{on_overrun,note}`；随 pull 下发、渲染进 prompt、Agent 可回报与自查 | **G1：没有执行面**；**G2：无下限**；**G3：无 cost/turns** |
| C | 目标循环时长预算 | `services/goal_loop/state_machine.py:31` 等 | 循环整体时长上限，超时进终态 | 与任务预算各管一段，不叠加 |
| D | AI 调用工作区预算门 | `services/ai/llm_service.py:169`、`services/ai/llm_service.py:23` | 平台自身 LLM 功能（任务助理/复杂度评估/OpenAI 兼容）超限 402 | 只管平台内调用，runtime 引擎调用**不经此路** |

### 1.2 关键缺口清单

- **G1 任务预算没有执行面。** `_effective_timeout`（`agent-runtime/src/runtime/task_executor.py:1188`）
  只在 `on_overrun == "stop"` 且配置了 `time_seconds` 时把剩余时长钳进超时；
  `tokens` 除了渲染进 prompt，没有任何拦截。`report` 策略下连时长都不钳。
- **G2 没有下限。** 全链路没有 `*_min` 字段，也没有「未达下限」的判定与回报。
- **G3 缺 cost / turns 预算。** Claude Code 的 `result` 行带 `total_cost_usd`、`num_turns`
  （实测见 §4），runtime 的 `cli_engines.py:308-330` 只取 `usage`，把这两个字段丢了；
  `llm_call_metrics.cost_usd` 只入金库，从不参与判定。
- **G4 runtime 遥测口径有偏差。** stream-json 的 `assistant` 行 `usage` 在某些后端
  （实测经 Anthropic 兼容代理的 deepseek 模型）**全为 0**，只有 `result` 行可信；
  而 `result.usage` 是**整段会话累计**（实测：`input=24,198`、`output=6,822`、
  `cache_read=165,248`），当前 `build_record` 只按 `input+output` 算，cache 被完全丢弃，
  逐轮进度也看不到。→ 执行中实时预算判定必须以**转录逐轮 usage**为源（§4 验证）。
- **G5 作用域预算的用量口径对 runtime 无效。**
  - `duration_minutes` 从 `agent_runs` 聚合（`budget_service.py:78`），但 pull 路径
    只建 `agent_task_attempts`（`api/agent_runtime_pull.py:546`），**不建 AgentRun**
    → runtime Agent 的时长预算永远是 0，永远不会触发。
  - `tokens` 只支持 workspace 级且读 `ai_request_logs`（平台内调用），runtime 引擎的
    消耗落在 `llm_call_metrics` → **workspace token 预算也管不到 runtime**。
- **G6 MCP 外部 Agent（Claude Code 直连 MCP 的真实路径）完全没有执行面。**
  `get_task_budget` / `report_task_budget` 要 Agent 主动调用；`update_task_status(done)`
  （`api/mcp/handlers/task_tools.py:174`）不检查超支；`create_task` 接受预算字段，
  但**领任务时拿不到**预算（`task.to_dict()` 有字段，`get_task_by_id` 却不再附
  `budget_status`，见 `api/tasks/shared.py:167`）。
- **G7 超预算后不会真的停。** `on_overrun=stop` 由 runtime 自己判断；平台侧即使判定
  超限也只是记录。而 runtime 其实**已有两条停机通道可直接复用**：
  WebSocket `cancel_task`（`agent-runtime/src/runtime/main.py:501`）与租约续约响应
  的 `cancel_requested`（`api/agent_runtime_pull.py:652` → `task_executor.py:1268`）。
- **G8 超支没有后果。** 不阻断 done、不写审批、不通知；本机 `budget.exceeded` 事件
  只在派发侧写（`budget_service.raise_budget_exceeded`，且要求存在 `task_id`）。
- **G9 预算「被谁合并」没有定义。** 作用域预算与任务预算同时存在时，谁优先、上限
  取 min 还是各自独立，没有任何文档或代码约定。

---

## 2. 预算模型 v2

### 2.1 维度与方向

```text
Budget:
  max:  tokens, cost_usd, time_seconds, turns   # 上限：硬，执行面强制
  min:  tokens, time_seconds                     # 下限：软，交付标准，配进展检查
  policy:
    on_overrun:  report | stop | ask             # ask = 写审批事件，暂停该任务派发
    on_underflow: report | ask                   # 默认 report（不硬失败，防刷量）
    note: str                                     # 随预算下发给执行者
```

- `tokens` 口径：**`billable_tokens = input_tokens + output_tokens`，不含 cache_read**
  （与现有 `llm_call_metrics.total_tokens` 完全一致）；cache 单独上报、单独展示，
  否则 Anthropic 的提示缓存会吃掉全部预算。
- `cost_usd` 依赖引擎上报（Claude Code 的 `total_cost_usd`），不自行估价；
  没有可信成本时该维度视为「未设置」，不做假判定。

### 2.2 作用域链与合并规则

预算按 `workspace → project → agent → task` 逐级叠加，**同一维度取最严格者**：

- 上限（max）：`min(各级上限)`；
- 下限（min）：`max(各级下限)`；
- 策略：任务级 `policy` 覆盖上层；未设置时继承上层默认；
- 周期：任务级预算以**任务生命周期累计**计（跨 attempt 累计，重试不重置——现有
  实现已经是累计语义）；作用域预算按各自 `period`。

编译结果随 pull / MCP 下发，并带 `sources`（每级生效值），让执行者和人看到
「这条上限是谁定的」。这样既保留现有 `budgets` 表语义（停止派发），又让任务预算
成为**执行面**，两者用同一份编译结果，G9 关闭。

### 2.3 存储

- `tasks.budget` JSON 列（新增迁移 `000039`），结构：
  ```json
  {"tokens_max": 50000, "tokens_min": 0,
   "time_seconds_max": 1800, "time_seconds_min": 600,
   "cost_usd_max": 3.0, "turns_max": 20,
   "on_overrun": "stop", "on_underflow": "report", "note": "先做核心链路"}
  ```
- 旧列 `token_budget` / `time_budget_seconds` / `budget_policy` **保留**，入口
  `normalize_task_budget`（`api/tasks/task_work_routing.py:92`）做双向映射，
  旧客户端零破坏；读侧以 `tasks.budget` 为准，缺失时回退旧三列。
- `budgets` 表扩展 `resource ∈ {tokens, cost_usd, duration_minutes, concurrent, turns}`；
  不新增 `scope_type=task`（任务级预算在 tasks 表，避免一张表两套语义）。

### 2.4 API / MCP 变更

| 接口 | 变更 |
|---|---|
| `GET /tasks/<id>` | `budget_status` 改为编译后的统一视图：`limits.{tokens,cost_usd,seconds,turns}.{max,min,used,remaining}` + `sources` + `overrun/underflow` |
| `POST /tasks/agent/<id>/budget-report` | 扩展 `cost_usd`、`turns`（可选）、`progress`（实质进展标记） |
| `GET /tasks/agent/<id>/budget` | 同上视图 |
| runtime pull payload | `payload.budget` 扩展 cost/turns/min + `sources` + `enforcement`（本引擎可用的硬闸清单） |
| MCP `create_task` / `get_task_by_id` / `list_my_tasks` / `search_tasks` | 创建接受完整 budget；**领任务即带** `budget_status`（G6 前半） |
| MCP 新增 `ack_task_overrun` | Agent 在 done 前对超支显式确认（可附说明） |

---

### 2.5 强制等级（enforcement level）——「保证」按可被谁推翻来分级

每个任务落库一个 **`tasks.budget_enforcement`** 字段，派发时随 payload 下发，
任务详情页与 API 直接可见。**不允许静默降级**：声称 `enforced` 而 hook 文件缺失/
不可读时，运行时必须报错或显式降级为 `observed` 并写审计。

| 等级 | 含义 | 预算能否被 Agent 自己推翻 | 触发条件 | 适用 |
|---|---|---|---|---|
| `metered` | **平台网关计量并切断**：LLM 流量经平台代理，服务端按 `task_id/attempt_id` 记账，超限前拒（402）、超限中切流 | **不能**（唯一出口，Agent 拿不到上游 key） | 任务使用平台签发的 LLM 启动凭据（§3.5.1） | runtime 托管执行、企业内部 Claude Code 接入 |
| `enforced` | **本地硬闸**：CLI 参数（turns/cost）+ hook（token/时长）+ 超时；Agent 以**专用 OS 用户**运行，闸门文件 root 只读、不在其可写路径 | 不能（同一 UID 下能改自己的 hook，靠 OS 隔离堵住） | runtime 托管 + 已配置执行用户与 hook 包 | 默认路径 |
| `observed` | 只能**事后**判定：hook 尽力拦截、平台聚合、`done` 门与 `ack` 问责 | 能（Agent 可自报少用量、绕过 hook） | 外部 MCP Agent（用户自己的 Claude Code） | 外部接入 |
| `unverified` | 未设置预算 | — | 任务无预算字段 | 存量任务 |

> **唯一能称为「保证」的是 `metered`**：平台是流量的必经之路，计量与切断都是服务端
> 行为，Agent 进程既没有上游 key 也没有第二跳网络。`enforced` 是「强约束但可被本地
> 篡改检测到」，`observed` 是「可信度靠 Agent 自觉 + 问责」，二者都必须如实标注。

---

## 3. 执行面：让 Claude Code 之类的接入真的按预算执行

### 3.1 三层闸门（缺一层都不算「保证」）

```text
第 1 层 prompt（软，所有引擎）
   │  _render_task_budget：额度、已用、剩余、策略（已有，扩展 cost/turns/min）
   ▼
第 2 层 本地硬闸（硬，即时，按引擎能力）
   │  a) 超时：min(CLI_ENGINE_TIMEOUT, 剩余 time_seconds)          ← 全策略启用
   │  b) 回合：claude --max-turns <剩余 turns>                       ← 已实测有效
   │  c) 成本：claude --max-budget-usd <剩余 cost>                   ← 已实测有效
   │  d) token：--settings 注入 hooks（PreToolUse deny + Stop block）← 已实测有效
   ▼
第 3 层 平台兜底（硬，最终保险，与引擎无关）
      a) 平台用 llm_call_metrics / attempts 聚合判定超限
      b) 经租约续约响应 budget_exceeded / 或 WS cancel_task 让 daemon 停子进程
      c) 超支进审批队列（on_overrun=ask），done 前必须 ack
```

为什么要三层：第 2 层依赖引擎特性（仅 Claude Code 有 CLI 级回合/成本参数），
Codex/OpenCode/自定义引擎只有超时；第 3 层不依赖任何引擎，是「平台权威」。
平台侧聚合是 fire-and-forget 上报，有延迟，所以**不能只靠第 3 层**做实时停止。

### 3.2 第 2 层怎么落地（runtime 侧）

- **超时（a）**：把 `_effective_timeout`（`task_executor.py:1188`）从「仅 stop 策略」
  改为「所有策略都钳制」：`timeout = min(cli_timeout, max(60, remaining_seconds))`。
  `report` 语义不变（到点按失败/继续由策略决定），但不再允许无限跑。
- **回合 / 成本（b、c）**：`_claude_argv`（`agent-runtime/src/runtime/cli_engines.py:73`）
  增加可选参数，值来自 `payload.budget.remaining`：
  ```python
  if budget and budget.get("on_overrun") == "stop":
      if turns_left: argv += ["--max-turns", str(turns_left)]
      if cost_left:  argv += ["--max-budget-usd", f"{cost_left:.6f}"]
  ```
  仅在「引擎=claude 且平台/引擎能给出可信值」时追加，否则跳过（不做半吊子估算）。
  注意 `--max-turns` / `--max-budget-usd` 是 print 模式参数，恰好就是 daemon 的用法。
- **token（d）——本项目唯一可行的实时 token 闸门**：Claude Code 没有 CLI 级 token 上限，
  但有两件事已实测成立：
  1. `--settings <file>` 能注入**仅本次运行**的 hooks（不污染工作树、不需要改用户全局配置）；
  2. `PreToolUse` 返回 `permissionDecision: deny` **在 `--dangerously-skip-permissions`
     下依然生效**（实测两次 Bash 调用都被拒，模型如实回答「没有执行、不会伪造」）。
  执行流程：
  - runtime 在任务临时目录写 `budget-gate.json`（预算 + 起止时间 + 任务号），并写
    `hook-gate.py`（随 runtime 分发，不落进 repo 工作树，避免 `git add -A` 把它提交进代码分支）；
  - 子进程环境注入 `TODO4AI_BUDGET_FILE`、`TODO4AI_BUDGET_TASK_ID`（走 `build_child_env`
    的 `extra`，不过白名单；只有预算数字，无凭据）；
  - `PreToolUse`：读转录（`transcript_path`）逐轮 `usage`（**按 `message.id` 去重**——
    实测转录每条 assistant 都重复两遍，去重后与 `result.usage` 逐项吻合：24,198 / 6,822 / 165,248）
    累计 `billable_tokens`；超过 `tokens_max` → deny 所有工具，理由写明「Token 预算已耗尽，
    请立即收尾并如实汇报未完成部分」；
  - `Stop`：`duration > time_seconds_max` → block 一次让模型收尾；`tokens < tokens_min`
    且仍有进展空间 → block（**必须自限次数并用 `stop_hook_active` 防环**——实测
    `stop_hook_active=true` 时仍可 block，不加自限会转圈）；
  - hook 自身任何异常 **fail-open**（放行 + 写 `budget.gate_error` 审计），绝不制造死锁。
    理由：闸门失效的代价（多花一点钱）远低于把用户任务锁死的代价。
- **遥测修复（贯穿）**：`build_record` 从 `result` 行补齐 `cost_usd`、`num_turns`、
  `cache_read_tokens`；`total_tokens` 维持 `input+output`；`result` 行缺失时回退
  transcript 去重累加。这样平台聚合与任务预算口径一致（§2.1）。

### 3.3 第 3 层怎么落地（平台侧）

- 租约续约响应（`api/agent_runtime_pull.py:649`）在 `cancel_requested` 旁增加
  `budget_exceeded: {tokens: {...}, seconds: {...}, policy}`；daemon 在
  `task_executor.py:1268` 同一分支置 `cancel_event`（复用已验证的取消链路，
  子进程 SIGTERM → `ENGINE_CANCELLED` → 按 `cancelled` 提交，或按策略以
  `BUDGET_EXCEEDED` 提交 failed）。
- `on_overrun=stop` 但不希望任务变「取消」时，用新失败码 `BUDGET_EXCEEDED`
  走 `failure_recovery.classify_failure`（`services/failure_recovery.py:138`）
  新增类别 `budget_exceeded`：非 quota、可重试一次（若平台判定用户可追加额度），
  写 `interaction_request(budget_exceeded)` 进审批队列——**复用 quota_guard 的模式**。
- **完成门（done gate）**：`update_task_status(done)`（MCP）与 runtime
  `commit succeeded` 前执行 `services/task_budget_enforcement.done_gate`：
  超支且 `on_overrun ∈ {stop, ask}` 时要求先 `ack_task_overrun`，否则返回
  `BUDGET_ACK_REQUIRED`；`report` 策略只写审批事件、不阻断。
- **commit 契约带用量**：`POST /agent/tasks/<id>/commit` 新增可选
  `budget_usage {tokens_used, seconds_used, cost_usd, turns_used}`，平台在
  **完成门判定前**先累计。原因见 §3.6。
- **派发门**：任务已超支且策略为 `stop/ask` 时 `pull` 不再派发（否则
  `failed → REVIEW → 重新领走` 会无限重派，每轮继续烧预算）。

### 3.6 真机实测修复的三个缺陷（2026-12-15，必须回归）

1. **陈旧 attempt 造成假超支**：`attempts_seconds` 把 `ended_at=NULL`、
   但已无活跃租约的陈旧 attempt 按 `now` 计时 → 任务 30 秒即判「时长超支」。
   修复：仅对有未过期活跃租约的未结束 attempt 计实时值。
2. **超支后无限重派**：`BUDGET_EXCEEDED` → `failed` → `REVIEW` → 又被 pull 领走，
   实测 30 秒一轮重派 6 次。修复：`_task_budget_exhausted` 派发门。
3. **引擎超时误判**：`cli_engines` 用 `FIRST_COMPLETED` 判超时，stdout 泵先 EOF
   时正常退出被误判 `ENGINE_TIMEOUT`（实测上限 1080s、15s 就超时）。
   修复：只以 `exit_task`/`cancel_task` 判定，按 deadline 循环。
4. **静默超支（最严重）**：上限 300 tokens、实际 19,538 tokens，任务仍 `DONE`。
   根因：daemon 的 `budget-report` 是 fire-and-forget，commit 先到时用量仍为 0，
   完成门看不到。修复：commit 自带 `budget_usage`，并在回报处去掉重复计数。

### 3.4 外部 Agent（用户自己的 Claude Code 通过 MCP 领任务）

这是「Claude Code 接进来干活」的现实路径，与 runtime 托管是两条不同的执行面：

1. **领任务即知预算**：`list_my_tasks` / `search_tasks` / `get_task_by_id` 返回
   `budget_status`（编译视图），Agent 不用额外调工具；
2. **自动上报**：下发 `budget-gate` 的同一份 hook 包（npm 包内置 `hooks/budget-gate.js`），
   用户在 Claude Code 里用 `--settings` 或项目 `.claude/settings.json` 挂上；
   token 判定读转录（去重），已用/剩余按 `get_task_budget` 校准，Stop 时调
   `report_task_budget` 自动回传——**G6 关闭**；
3. **兜底**：服务端 `done` 门与作用域派发门照常生效；完全无法观测的执行
   （例如用户绕过 hook 手跑）只能事后审计，文档中明确写清这个边界。

MCP 是 stdio-only，MCP Server 无法直接控制宿主 CLI 进程，所以 hook 只能由用户
在客户端配置层挂载——这是产品契约的一部分，要在接入文档里写清楚（已有
`docs/AI_CLIENT_INTEGRATION.md` 扩一节）。

### 3.5 把「保证」做实的三个机制

#### 3.5.1 `metered`：LLM 网关计量（计量权收回平台）

这是唯一不依赖 Agent 自觉的机制。做法：

1. 派发任务时，平台为**该次 attempt**签发一枚短期、单任务绑定的 LLM 启动凭据
   （复用现成的 `agent_runtime_grants` / 租约密钥通道，`api/agent_runtime_grants.py`），
   不落盘；
2. `payload.lease_env` 注入 `ANTHROPIC_BASE_URL=<平台网关>/llm/v1` +
   `ANTHROPIC_AUTH_TOKEN=<启动凭据>`（现有 `cli_engines.py:_provider_env` 已支持放
   `ANTHROPIC_BASE_URL`，无需改引擎）；
3. 平台网关按 `task_id + attempt_id` 记账：每次上游响应的 `usage` 落地到
   `llm_call_metrics` 之后才转发给 Agent；**请求前**按已用 + 预估（上一次输入
   长度）判定，超限直接 402 `BUDGET_EXCEEDED`，Agent 收到的是明确错误；
4. 网关拒绝时同时把该 attempt 标记超支并触发 §3.3 的审批/停机路径。

代价与边界：
- 只对「走 Anthropic 兼容协议」的引擎有效（Claude Code / Codex 走 OpenAI 协议需另
  一套转换，Opencode 同理）；自建代理/第三方模型时金额不可比，token 仍可比；
- 网关是**新的单点**：必须做超时、熔断、上游故障时的 fail-open 策略（否则预算
  保证变成可用性事故）；
- 平台不持有用户上游 key 的场景（用户坚持自带 key）不适用，此时退回 `enforced`。

#### 3.5.2 `enforced`：OS 隔离 + hook 包完整性

- runtime 以**专用非特权用户**（`todo4ai-agent`）运行 CLI 子进程，租约密钥与
  hook 文件放在该用户**不可写**的目录（root 只读 / 文件 444），hook 的预算参数
  从环境变量读取（环境变量由 runtime 注入，子进程内可读、不可被 Agent 持久篡改）；
- daemon 启动时对 hook 包做 SHA-256 清单校验，与 npm 包发布的清单比对，不一致
  → 拒绝启动或显式降级为 `observed` 并写审计；
- 引擎侧再叠一层：`--settings` 指向的 settings 文件只读，`PreToolUse`/`Stop` 的
  是非判断在脚本内完成，Agent 的 shell 无法改写（路径不在工作区）；
- 这一层仍然是「可检测的强约束」：能阻止 99% 的越界，但同一内核/root 场景下
  理论上仍可被绕过。文档里如实标注，不宣称等于 `metered`。

#### 3.5.3 `observed`：可观测 + 问责（外部 Agent）

- 领任务带编译后的 `budget_status` 与 `enforcement`，hook 包尽力拦截；
- `done` 门：超支且 `on_overrun=ask` 时必须 `ack_task_overrun`，否则 400；
- 平台按 `llm_call_metrics` 聚合与 Agent 回报取 **max**（沿用现有口径），并记录
  `budget.observed_only` 审计：该任务的强制等级、是否挂 hook、hook 版本；
- 指标化：`observed` 任务占比、超支率、hook 覆盖率进看板，让人看见「这里没有保证」。

---

## 4. 机制实测记录（本机 Claude Code 2.1.346，2026-12-15）

| 机制 | 命令/方式 | 结果 |
|---|---|---|
| `--max-budget-usd` | `claude -p ... --max-budget-usd 0.0001` | `subtype=error_max_budget_usd`、`is_error=true`、exit 1、`total_cost_usd` 仍上报 |
| `--max-turns` | `claude -p ... --max-turns 1`（带一次工具调用） | `subtype=error_max_turns`、`terminal_reason=max_turns`、exit 1 |
| `result` 行 usage 语义 | 9 轮会话 | `input=24,198 / output=6,822 / cache_read=165,248`，**整段累计** |
| 转录逐轮 usage | 同上转录 | 每条 assistant 重复两次；**按 `message.id` 去重后与 result.usage 完全吻合** |
| stream `assistant` 行 usage | 同一次运行 | 经兼容代理时全为 0 → **不能用于实时判定** |
| `PreToolUse` deny | 项目 settings，`--dangerously-skip-permissions` | 两次 Bash 均被拒；模型如实报告「未执行、不伪造」 |
| `Stop` block 连续 | 同一次运行 | `stop_hook_active=true` 时仍可 block（需脚本自限次数） |
| `--settings` 注入 hook | 外部临时 settings 文件 | 生效（不写入工作树） |

注意：`settings.json` 里的 `maxBudgetUsd` 字段**不生效**（实测超限仍成功），
只能用 CLI 参数 `--max-budget-usd`；`--max-budget-usd` 以平台计价为准，
自建代理/第三方模型下金额可能不可比，故仅作辅助维度。

---

## 5. 实施顺序与验收

### P0：任务预算真正刹得住（runtime + api-server，约 2–3 天）

1. 迁移 `000039`：`tasks.budget`；`normalize_task_budget` 双向兼容；编译服务
   `services/task_budget_service.compile_budget(task)`（含作用域叠加）。
2. runtime：超时全策略钳制、`--max-turns` / `--max-budget-usd`、`--settings` 注入
   budget-gate hooks、遥测补 `cost_usd/num_turns/cache_read`。
3. 平台兜底：租约续约 `budget_exceeded`、daemon `cancel_event`、`BUDGET_EXCEEDED`
   失败码与审批事件。
4. 验收（必须实测，不只看单测）：
   - 建一个 `tokens_max=20000, time_seconds_max=120, on_overrun=stop` 的任务，
     执行中触发 token 上限 → 子进程被拒工具/被停、提交 `failed(BUDGET_EXCEEDED)`、
     任务时间线与审批队列有记录；
   - 时长上限到点 → `ENGINE_TIMEOUT`/`BUDGET_EXCEEDED`，attempt 标记正确；
   - `report` 策略下超支只告警不停；
   - 无预算任务行为零变化（回归）。

### P1：模型与入口补齐（api-server + mcp + webpage）

`cost_usd` / `turns` / `*_min` 全链路（模型、编译、下发、回报、MCP schema、
创建/编辑表单、详情页展示「目标/已用/剩余/超支/未达下限」）；`done` 门 +
`ack_task_overrun`。

### P2：外部 MCP Agent 执行面

领任务带预算、npm 包内置 budget-gate hook、接入文档新增一节；验证：用本机
Claude Code 通过 MCP 跑一个带预算任务，hook 拒绝后如实上报。

### P3：作用域预算对 runtime 生效 + 治理

**已完成（2026-12-15，api-server `c4d7245` / webpage `7063522`）**：

- ✅ `budget_service.get_usage` 口径切换：`tokens`/`cost_usd`/`num_turns` 改为
  `llm_call_metrics` 聚合（workspace/agent 按归属、project 按任务集合），并叠加
  平台内 `ai_request_logs`；`duration_minutes` 叠加 `agent_task_attempts`
  （陈旧 ACTIVE 行不计，防假超支）。
- ✅ `Budget.RESOURCES` 扩展 `cost_usd` / `num_turns`；成本预算存储用「分」、
  API 面用美元（修复 0.15 被 int 截断成 0 的缺陷）；`llm_call_metrics.num_turns`
  新列 + 迁移 000040。
- ✅ 前端预算配额 Tab 新增成本/回合数资源，成本上限支持 2 位小数。
- ✅ 真机验证：workspace token 预算 20,000，两次真实 Claude Code 累计 38,271
  tokens 后第三个任务 `pull` 返回 `budget_block`；cost 预算 0.15 按 0.163 触发。
- ✅ **审批闭环**（`08bc7c8` / `e6fe063`）：
  `POST /workspaces/<id>/budget-approvals/<interaction_id>/decide` ——
  `approved` 追加额度（上限抬到「已用+增量」或清空）并把任务恢复 TODO 重新派发，
  `rejected` 保持暂停；写 `interaction_approval` 使超支退出 pending 队列；
  幂等（重复裁决不重复追加）；审计 `budget.approval_*`。前端预算配额 Tab 新增
  「待审批的预算超支」区块（追加额度 / 拒绝）。
- ✅ **治理指标**：`GET /workspaces/<id>/budgets/metrics` —— 设置预算任务数、
  超支/未达下限数、平均 tokens 用量比、强制等级分布（含 `degraded` 计数，
  护栏「0 静默超支」的观测面）。
- ✅ 真机验证（审批）：超支任务进 pending → 批准追加 10,000 → 上限 100→15,000、
  `overrun=false`、pending 清空、任务回 TODO。

**P3 全部完成**，无遗留项。

### P4：`metered` 网关 + 强制等级全链路（把「保证」做实）

**已完成（2026-12-15，api-server `7d42e34` / agent-runtime `e74a487`）**：

1. ✅ 平台 LLM 网关：`api/llm_gateway.py` + `services/llm_gateway.py` ——
   `/todo-for-ai/api/v1/llm-gateway/v1/messages`（Anthropic 兼容）+ `count_tokens`；
   单任务绑定 `LlmGatewayToken`（`lgw_`，只存哈希、ttl 对齐 attempt）；
   请求前按已用+预算判定，超限 **402** 且不接触上游；响应 usage 落
   `llm_call_metrics(engine=gateway)`（billable=input+output，cache 单列）；
   上游故障 **fail-open**（502 + failed 指标，不把预算保证变成可用性事故）；
   上游未配置时 **503**，不假装 metered。上游凭据只从部署环境
   （`LLM_GATEWAY_UPSTREAM_*`）读取，并对客户端凭据做替换。
2. ✅ 派发：网关启用且有预算时签发凭据，`lease_env` 注入
   `ANTHROPIC_BASE_URL`/`ANTHROPIC_AUTH_TOKEN`/`GATEWAY_TOKEN_ID`，
   `payload.enforcement=metered`；签发失败降级 `enforced`。
3. ✅ 账本对账：`GET /workspaces/<id>/llm-gateway/reconcile` —— gateway 与
   非 gateway 的 token 占比；`consistent=false` 即暴露「有流量绕过网关」。
4. ✅ runtime：存在网关凭据时剥离 `ANTHROPIC_API_KEY`/上游 token，
   防止 Agent 绕过。
5. ✅ 真机验证（假上游）：第一次转发 200 并记账 1800+200=2000（cache 5000 单列）；
   同凭据第二次 **402 `budget_exceeded`**（未接触上游）。

6. ✅ **网关熔断**（`55fad9b`）：连续 3 次上游故障后 30 秒快速失败
   （503 `gateway_breaker_open`），成功即复位；`status` 端点暴露 `breaker_open`。
   这是可用性保护——上游挂掉时不该让每个请求都等满超时。
7. ✅ **enforced 完整性校验**（`f054ecc`）：`budget_gate.verify_integrity`
   与 `BUDGET_HOOK_DIGEST` 比对 SHA-256；`payload.enforcement=enforced` 且
   摘要不一致时**不挂闸门**并记 `_budget_gate_degraded` —— 不假装有硬闸。
   未配置摘要视为「未启用校验」（不影响非 enforced 部署）。

✅ **OS 隔离已落地（2026-12-15）**：

- `agent-runtime/src/sandbox/privileges.py`：`SANDBOX_RUN_USER`/`SANDBOX_RUN_GROUP`
  配置降权用户；`subprocess_privilege_kwargs()` 返回 asyncio 原生
  `user`/`group`/`extra_groups=[]`（清空 root 附带组）。非 root / 未配置时
  **不降权**，`status()` 如实返回 `not_root`/`target_user_not_configured`——
  不假装已隔离。
- 接入点：CLI 引擎子进程（`cli_engines.run`）、沙箱 DoD 验证命令
  （`sandbox/executor.py` 两处）全部降权。**降权失败即子进程启动失败
  （fail-closed）**，绝不以 daemon 权限顶替。
- 闸门目录权限：降权启用时 `0755`/文件 `0644`（Agent 可读、**不可写**），
  未降权保持 `0700`/`0600`。
- 部署：`runtimes/cli-agents/Dockerfile` 创建 `todo4ai-agent` 用户并把
  `budget_gate.py` 复制到 root 拥有的 `/app/hooks`；daemon 以 root 启动
  （setuid 前提），每个子进程降权。compose 增加 `SANDBOX_RUN_USER`。
- 真机验证：`scripts/os_isolation_check.py` 在 root 容器中跑 7 项——
  子进程真实 uid=999、Agent 用户可读不可写闸门文件与目录、未配置时如实报告。
  已接入 CI `budget-guarantee` job（root 容器执行，非 root 环境 SKIP）。
- **工作区归属**：降权后 CLI 在工作区里读写，工作区/仓库副本必须 chown 给
  目标用户（否则 PermissionError）；`prepare_tree_for_target_user` 负责。
- 门禁：`isolation.{module,cli,sandbox,workspace}` 四项按**调用**检查，
  拆掉任一接入点即 FAIL（已用撤销 `subprocess_privilege_kwargs()` 调用验证）。

**§3.5.2 全部完成**（metered 网关 + enforced OS 隔离 + observed 问责）。

### P5：保证机制的回归门禁（防止愿景随时间失守）

把「保证」做成可执行的 CI/巡检项，而不是文档承诺：

| 门禁 | 做法 |
|---|---|
| 引擎参数不回归 | runtime 单测：`_claude_argv` 在 `on_overrun=stop` 且剩余 turns/cost 时必带 `--max-turns` / `--max-budget-usd`；超时钳制对所有策略生效 |
| hook 包完整性 | npm 包发布前对 `hooks/` 做 SHA-256 清单并随包发布；runtime 启动校验 |
| 强制等级不静默 | api-server 测试：声称 `enforced` 但无 hook 包/无执行用户 → 返回 422 或写降级审计 |
| 超支不静默 | `done` 门单测：超支未 ack → 400；`raise_budget_exceeded` 幂等与事件落库（已有回归） |
| 用量口径一致 | 单测钉死 `billable_tokens = input+output`（不含 cache_read），`build_record` 不得改口径；网关账本与 `llm_call_metrics` 对账脚本 |
| 真实端到端 | 本机起临时实例，用真实 Claude Code（测两套凭据）跑 `metered`/`enforced`/`observed` 各一条任务，断言：超支/未达下限/审计/审批/展示五处一致 |

**实现（2026-12-15，`906a220` / runtime hook 清单提交）**：

- `scripts/budget_guarantee_gate.py`：20 项检查，失败即 exit 1。
  关键设计：引擎参数与完成门**执行真实代码 / AST 检查真实调用**，不做字符串
  匹配——反向验证证明字符串匹配会被「删掉生长行但保留字面量」绕过。
  已用三次篡改验证会 FAIL：删 `--max-turns`、清单过期、删 `done_gate` 调用。
- `agent-runtime/scripts/hook_digest.py`：生成 `src/runtime/hooks.manifest.json`
  （`--write`）与 `BUDGET_HOOK_DIGEST`（`--env`）。
- `scripts/budget_guarantee_e2e.py`：起 127.0.0.1 临时实例（用完即关），断言
  `observed` 的「超支 → done 门拦截 → 审批入队 → 详情标记 → 用量落库」链路，
  以及 `metered` 网关路由可用且不崩。
- CI 新增 `budget-guarantee` job（不依赖 DB/Redis），并纳入 notify 的结果校验。
- `tests/unit/services/test_budget_gate_script.py`：**门禁自身**被单测保护。

---

## 6. 风险与取舍

- **不能宣称「任何接入方式都 100% 守预算」。** 计量权在 Agent 手里的形态（外部 MCP、
  用户自带上游 key）只能 `observed`；只有 `metered` 网关是硬保证。产品文案与看板
  必须按 `enforcement` 等级区分，否则就是虚假安全感——这是本设计的第一原则。
- **网关是新的单点与新的成本中心**。必须 fail-open（宁可多花不可停摆）并熔断，
  且不能把用户的上游 key 暴露给任何一方。
- **token 口径必须写死为 billable（不含 cache）并文档化**，否则和 Anthropic 缓存
  叠加后预算会瞬间「超支」或永远「用不完」。
- **下限是软的**。建议默认关闭，只在显式设置时生效，且必须同时满足「有实质进展」
  才继续 block，否则会把 Agent 逼成刷量空转。
- **hook 依赖 Claude Code 特性**（本机 2.1.346 实测；其它版本需回归）。其他引擎
  降级为超时 + 平台兜底，不会假装有 token 闸门。
- **平台聚合有延迟**（fire-and-forget），第 3 层只作保险；实时停止必须靠第 2 层或
  网关层。
- **子进程挂 hook 的成本**：每次工具调用一次 Python 启动（~50–100ms），只读转录
  尾部即可优化；预算未设置时 hook 第一行直接放行，零影响。
- **OS 隔离与「专用执行用户」改变现有部署形态**：需要 systemd/容器层面的用户与
  权限改造，私有化部署文档要同步。

---

## 7. 本轮真机验证清单（2026-12-15，本机 Claude Code 2.1.346）

全部为真实进程、真实转录、真实 hook，不是推断：

| 断言 | 结果 |
|---|---|
| `--max-budget-usd 0.0001` 生效 | `subtype=error_max_budget_usd`、`is_error=true`、exit 1 |
| `--max-turns 1` + 一次工具调用生效 | `subtype=error_max_turns`、`terminal_reason=max_turns`、exit 1 |
| `result.usage` 是整段累计 | 9 轮会话：`input=24,198 / output=6,822 / cache_read=165,248` |
| 转录逐轮 usage 可用 | 每条 assistant 重复两次，按 `message.id` 去重后与 `result.usage` 逐项吻合 |
| `assistant` 行 usage 不可用于实时判定 | 经兼容代理时全为 0 |
| `PreToolUse deny` 在 `--dangerously-skip-permissions` 下生效 | 两次 Bash 均被拒，模型如实报告未执行 |
| `Stop` 在 `stop_hook_active=true` 时仍可 block | 需 hook 自限次数，否则转圈 |
| `--settings <file>` 注入 hook 生效且不落工作树 | 是 |
| `settings.json.maxBudgetUsd` 不生效 | 超限仍成功，只能用 CLI 参数 |

历史调试痕迹（探测目录、`/tmp/cc-*`）已清理。

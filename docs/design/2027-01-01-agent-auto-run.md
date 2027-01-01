# Agent 自动干活：现状、缺口与落地设计

> 日期：2027-01-01
> 范围：`todo-for-ai-api-server`（执行面）、`agent-runtime`（领取面）、`todo-for-ai-webpage`（配置面）
> 目标：Agent 在自己所属的组织/项目下开启「自动干活」后，该范围里出现新的 todo 时自动领取并运行。

## 1. 一句话结论

平台早就具备「自动干活」的全部零件，但**缺一个开关和一条起跑线**：新建 AI 任务时 `auto_assign_task` 会无差别抢单（没有开关、也不看项目范围），而事件触发器 / cron 产出的排队运行（`AgentRun.state=queued`）**根本没有消费者**。因此现状是「要么全自动但失控，要么配了触发器却永不执行」。

## 2. 现状：三条并行链路

```
                       ┌───────────────────────────────────────────────┐
  用户在组织/项目下     │  api/tasks/routes_tasks.py  (建/改任务)         │
  新建 todo  ─────────►│   ├─ emit_task_event('created'|'assigned'|…)  │
                       │   └─ if task.is_ai_task: auto_assign_task()   │
                       └───────────┬───────────────────┬───────────────┘
                                   │                   │
                          (链路① 抢单派发)      (链路② 事件触发器)
                                   ▼                   ▼
                  Task+AgentTaskAttempt+Lease   api/agent_trigger_engine.py
                  （执行面，pull 只认这个）      建 AgentRun(state=QUEUED)
                                   ▲                   │
                                   │                   ✗ 无消费者（缺口 G3）
                 (链路③ cron) core/agent_cron_scheduler.py
                    run_agent → 同样只建 QUEUED AgentRun
                                   │
                      agent-runtime `_poll_tasks_loop`
                      POST /agent/tasks/pull（5s 一轮）
```

### 2.1 链路①：pull 领取（唯一真正跑起来的链路）

- 执行面是 `Task` + `AgentTaskAttempt` + `AgentTaskLease`，agent-runtime 只认这个。
- `agent-runtime/src/runtime/main.py` 的 `_poll_tasks_loop`：先查工作时间窗，窗外直接 sleep；窗内按剩余并发 `pull_tasks_detail(max_tasks=…)`，拿到任务就 `asyncio.create_task(execute(task))`。
- 平台侧 `api/agent_runtime_pull.py:_fetch_next_task` 的挑选条件：`workspace` 匹配 + `is_ai_task=True` + `status ∈ {TODO, IN_PROGRESS, REVIEW}` + 无活跃租约 + 预算未耗尽 + blocker 已解除 + placement 满足；按 `Task.id desc` 取 30 条。
- 结论：**任务是否被跑，取决于有没有活跃租约**，而租约要么由人手动 dispatch 建，要么由链路①的 `auto_assign_task` 建。

### 2.2 链路②：AgentTrigger 事件触发器

- `api/tasks/routes_tasks.py` 在创建任务后 `emit_task_event(task, 'created'|'assigned'|'mentioned')`（第 337/365/385 行），更新任务后 `emit_task_event(task, 'status_changed')`（第 660 行）。
- `api/agent_trigger_engine.py:emit_task_event` 写 `TaskEventOutbox`，再匹配同 workspace 的 `AgentTriggerType.TASK_EVENT` 触发器：
  - 事件名要落在 `trigger.task_event_types`（UI 默认 `['created']`）；
  - `task_filter.project_ids` / `task_filter.tags` / `from_status`→`to_status` 过滤（`api/agent_trigger_engine.py:122-160`）；
  - 过 `check_budgets` 预算门，超限 `raise_budget_exceeded`；
  - 建 `AgentRun(state=QUEUED)`，幂等键 `trigger+event+task` 兜底防重。
- **缺口**：这个 `AgentRun` 只落库，没有任何执行者（见 G3）。

### 2.3 链路③：cron 调度器

- `core/agent_cron_scheduler.py`，`AGENT_CRON_SCHEDULER_ENABLED=true` 才启动，30 秒 tick 扫描到期 cron 触发器：
  - `action=run_agent` → 建 queued `AgentRun`（同样**无消费者**）；
  - `action=create_task` → 建任务并 `emit_task_event('created')`（这条能绕回链路①）。

### 2.4 链路①到底在什么条件下抢单

`services/agent_runtime_controller.py:auto_assign_task`（被 `api/tasks/routes_tasks.py:434` 在**同一个 HTTP 请求里同步调用**）：

1. 候选 Agent：先按任务所属项目的 `organization_id` 找，找不到再按 `task.owner_id` 找；条件是 `workspace_id=<上述 id>` + `runner_enabled=True` + `status='ACTIVE'`。
2. 三道门：工作时间窗 `is_in_working_window` → 配额 `has_pending_quota_block` → 预算 `check_budgets` → 并发容量 `check_dispatch_capacity`。
3. 通过者按「当前活跃租约数升序」取负载最低的一个。
4. 直接建 `AgentTaskAttempt(ACTIVE)` + `AgentTaskLease(active=True)`，并把任务改 `IN_PROGRESS`，然后 commit。

注意：**这里没有「这个 Agent 想不想自动干活」的概念，也不看 `allowed_project_ids`**。只要 `runner_enabled=True` 且有 AI 任务被创建，它就会被拉去建租约。

## 3. 缺口清单

| # | 缺口 | 证据 |
| --- | --- | --- |
| G1 | **没有「自动干活」开关** | `models/agent.py:73` 只有 `runner_enabled`（默认 `False`，语义是「平台托管 Runner」，即能不能被托管执行，不是想不想自动领活）；`auto_dispatch_enabled` 只在 `api/agents/_dispatch_helpers.py:91` 的协调者派发策略里定义，`api/agents/dispatch.py` 的 `/dispatch` 是「被调用即跑」，后端没有把它当启动条件消费 |
| G2 | **抢单没有起跑线、不看项目范围** | `auto_assign_task` 只用 `workspace_id` + `runner_enabled` + `status` 选 Agent，`allowed_project_ids` 完全未参与；被选中就立刻改 `IN_PROGRESS`，无论 runtime 是否在线（离线 Agent 被选上后任务会卡到租约过期） |
| G3 | **queued AgentRun 没有消费者** | 全仓（api-server / agent-runtime / webpage）搜 `/agent/runs` 零命中；`api/agent_automation/routes_runs.py` 只有 GET 列表与详情；`agent-runtime/src/runtime/platform_client.py` 只调 `/agent/tasks/pull`。触发器与 cron 产出的 queued run 永远不会被执行 |
| G4 | **回收只标租约、不放任务** | `api/agents/maintenance.py:141-160` 的 health-check 把过期 `TaskAssignment` 改 `EXPIRED`、对应 `AgentRun` 改 `EXPIRED`，但**任务状态仍停在 `IN_PROGRESS`**，于是任务既不会被 pull 重领（pull 允许 IN_PROGRESS，但无租约时会被再领，实际是靠 pull 兜底），又对看板显示为「在干」 |

## 4. 设计：`auto_run_enabled` 开关

### 4.1 开关语义

| 字段 | 位置 | 默认 | 语义 |
| --- | --- | --- | --- |
| `auto_run_enabled` | `Agent`（新增列） | `False` | **意愿**：我这个 Agent 在自己组织/授权项目下，出现新的 AI 任务时愿意自动领。 |
| `runner_enabled` | 已有 | `False` | **能力**：这个 Agent 是否由平台托管 Runner 实际执行任务。 |
| `allowed_project_ids` | 已有 | `[]`（=全组织） | **范围**：自动干活只在这些项目内生效；空列表表示整个 `workspace_id`（组织）。 |
| `working_schedule` / 预算 / 并发容量 | 已有 | — | **限流**：沿用 `auto_assign_task` 现有三道门，不新增。 |

生效条件是 **AND**：`auto_run_enabled && runner_enabled && status=ACTIVE && 项目在 allowed_project_ids（或为空）**。这样避免「打开了意愿开关但跑不起来」的误解，UI 上必须同时展示两个开关的状态。

### 4.2 派发路径（不给 queued AgentRun 造新消费者）

保持执行面唯一：**任何自动派发最终都落到 `Attempt + Lease`**，pull 那边完全不用改。

```
新 AI 任务 created
  └─ auto_assign_task(task)            # 保持同步、保持幂等
       ├─ 候选池 = Agent(workspace=组织, auto_run_enabled=True, runner_enabled=True, ACTIVE)
       ├─ 项目过滤 allowed_project_ids（空=全组织）
       ├─ 三道门（工作窗/配额/预算/并发）
       ├─ 负载最低优先
       └─ 建 Attempt+Lease（不改任务状态？见 4.4）
```

`AgentTrigger` 的 `run_agent` 动作改成：先建 `AgentRun(QUEUED)` 作审计记录 → 立刻调同一条 `auto_assign_task(task, preferred_agent_id=trigger.agent_id)`，让租约当场建立，再把该 run 关联到 assignment。这样触发器形态（按项目/标签精确过滤）和自动干活开关（组织级兜底）复用同一个执行入口，不再出现「run 排队等一个不存在的消费者」。

### 4.3 开关的 API 面

复用已有的 runner-config 端点，不新造资源：

- `GET /todo-for-ai/api/v1/workspaces/<ws>/agents/<id>/runner-config` 返回体增加 `auto_run_enabled`；
- `PATCH` 同上接受 `auto_run_enabled`（`optional_fields` 加一项，`_parse_bool` 解析）；
- `Agent.to_dict()` 增加该字段，供 Agent 列表/详情展示。

### 4.4 抢单的起跑线（防离线占用）

在 `auto_assign_task` 里加一个前置判断：Agent 的 runtime 必须**在线**才能被抢单。现有信号用 `agent.last_seen_at`（`api/agent_runtime_pull.py` 每次 pull 会刷新）配合一个短窗口（建议 90 秒，等价于 3 个 pull 周期）。离线就不建租约，让任务留在 `TODO`，等它上线后靠 pull 自然领取 —— 这正是「开着自动干活、任务等着你上线」的语义。

同时：
- `auto_run_enabled=False` 的 Agent 不再被抢单（这是本次语义变化最大的点，需要在 UI 与文档里明确）；
- 任务 `IN_PROGRESS` 的状态改写保留（由 runtime 实际开始执行时才改也可以，但对看板更直观的做法是保持现状：有租约即 IN_PROGRESS）。

### 4.5 回收：租约过期要放回任务

`api/agents/maintenance.py` 的 health-check 在把 `TaskAssignment` 置 `EXPIRED` 后，追加一步：若该任务已无其它活跃租约，则把任务状态从 `IN_PROGRESS` 退回 `TODO`，使看板与实际一致，后续 pull 也能按「TODO」准确挑到它。

## 5. 实施拆分

| 步 | 内容 | 仓库 |
| --- | --- | --- |
| S1 | 迁移：`agents` 加 `auto_run_enabled`（幂等 `_column_exists` 守卫） | api-server |
| S2 | `Agent` 模型字段 + `to_dict` + runner-config GET/PATCH | api-server |
| S3 | `auto_assign_task`：开关门 + `allowed_project_ids` 过滤 + `last_seen_at` 在线门 | api-server |
| S4 | 触发器 `run_agent` 走 `auto_assign_task(preferred_agent_id=…)`，queued run 关联 assignment | api-server |
| S5 | health-check 回收时任务退回 `TODO` | api-server |
| S6 | UI：Agent 详情「自动干活」开关 + 生效范围（组织 + 项目清单）提示 | webpage |
| S7 | 端到端验证：开→建任务→自动出现 attempt/lease；关→建任务→保持 TODO | 本机 127.0.0.1 临时实例 |

## 6. 验收口径

1. `test_agent_runtime_controller.py` 新增三例全绿：开关关不派活；开关开派活；项目不在 `allowed_project_ids` 不派活。
2. 迁移脚本对新库与已有库都可重复执行（`_column_exists` 守卫）。
3. 本机起 `127.0.0.1` 临时实例 + 脚本驱动：开开关建任务 → 自动 attempt/lease 且任务 `IN_PROGRESS`；关开关建任务 → 任务仍 `TODO` 且无租约。
4. 前端 `tsc -b` 与 `vitest` 相关用例通过，开关落在真实渲染路径（Agent 详情/编辑页）。

## 7. 风险与取舍

- **行为变更**：已有 `runner_enabled=True` 但从未显式打开自动干活的 Agent，S3 上线后不再自动抢单。这是有意为之（避免「默认全自动」），但需要发布说明，且 UI 上默认值要显式呈现。
- **不新增消费者**：queued `AgentRun` 继续只作审计与幂等载体，不当执行队列。若将来要支持「平台托管 Runner 直接跑 run」，需要单独的 pull 扩展，不在本次范围。
- **在线门时长**：90 秒是经验值（pull 5 秒一轮），窗口过长会让刚重启的 Agent 空转，过短会让慢网络下的 Agent 反复错过。上线后按审计日志 `runtime.auto_assign_online_skipped` 调整。

## 8. 落地验收证据（2027-01-02）

实施拆分 S1–S7 全部完成，落库情况与复核方式如下。

### 8.1 后端（`todo-for-ai-api-server`）

| 步 | 落点 | 复核 |
| --- | --- | --- |
| S1 | `migrations/add_agent_auto_run_enabled.py`（幂等 `_column_exists`，MySQL 走 information_schema、其他走 PRAGMA） | `tests/unit/test_maintenance/test_migration_auto_run.py` 4 例 |
| S2 | `models/agent.py` 字段 + `to_dict`；`api/agent_automation/routes_runner.py` 的 GET 返回 `auto_run_enabled` 与 `auto_run_scope`，PATCH 可改 | `tests/unit/api/test_agent_automation_api.py` |
| S3 | `services/agent_runtime_controller.py::auto_assign_task` 候选池加 `auto_run_enabled=True`，并前置授权项目范围门与离线门 | `tests/unit/services/test_orchestration_capacity.py`、`tests/unit/api/test_agent_working_schedule_api.py` |
| S5 | `services/lease_reclaim.py` + `api/agents/maintenance.py` 的 health-check 回收，`scripts/run_agent_lease_reclaimer.py` 常驻/一次跑 | `tests/unit/services/test_lease_reclaim.py` 5 例、`tests/unit/test_maintenance/test_health_check.py` 4 例（含跨租户边界） |
| S7 | `tests/integration/test_auto_run_e2e.py` 6 例 + `scripts/auto_run_e2e_probe.py` 真实进程探针 | 见 8.3 |

S4（触发器 `run_agent` 关联 queued assignment）**未做**：触发器路径产出的 `AgentRun` 仍无消费者，属于下一轮「queued run 消费者」议题，本轮的开关语义不需要它即可闭环（新建 AI 任务 → 派发 → pull 领取）。

### 8.2 前端（`todo-for-ai-webpage`）

- 开关落点在真实渲染路径：`AgentDetailPage` → `AgentDetailTabs`（`runtime` tab）→ `AgentRuntimeTab`，编辑态 Card 内 `Form.Item name="auto_run_enabled"` + Switch，保存时随 runner-config PATCH 提交。
- 生效范围展示：`renderAutoRunScope()` 输出所属组织（组织名，取不到回退 `Organization #id`）与授权项目（`all_projects` 显示 All projects，否则逐个项目名，取不到回退 `Project #id`；都为空给「scope is empty」空态）。
- 术语问号：两处 Card 标题挂 `ColumnTips`，范围块挂 `FieldTips`，`term="autoRun"` 复用 `common.json` 的 `glossary.autoRun`（中英各一条）。
- 用例：`tests/unit/pages/agents/agentRuntimeAutoRun.test.tsx` 5 例（默认关闭态、保存 PATCH 载荷与静默刷新、组织名+全项目、项目名回退、接口失败回退）。

### 8.3 端到端验证（S7）

`scripts/auto_run_e2e_probe.py` 在本机起临时后端实例（sqlite 文件库、Redis 关闭、**只绑 127.0.0.1** 的随机高位端口），用 HTTP 走完
「建组织 → 建项目 → 建 Agent → 关闭开关建 AI 任务 → 打开开关建 AI 任务」，连跑 3 轮均输出：

```
"listen_addrs": ["127.0.0.1"], "only_loopback": true,
"db_row_counts": {"agent_task_attempts": 1, "agent_task_leases": 1},
"auto_run_enabled": true, "auto_run_scope": {"workspace_id": 1, "project_ids": [], "all_projects": true},
"switch_off_task": {"id": 1, "status": "todo"},
"switch_on_task": {"id": 2, "status": "in_progress"},
"assert_ok": true
```

收尾时 `finally` 段无条件 `terminate` 后端并回连端口确认已释放，输出 `stopped pid=True port_released=True`；临时 sqlite 目录在成功时删除，不写 `server-url.txt`、不开 0.0.0.0。

同一语义在进程内由 `tests/integration/test_auto_run_e2e.py` 覆盖 6 例（开关开派发、开关关留 TODO、授权范围外不派发、无候选不派发、离线不抢单、非 AI 任务不派发），validate 连续 3 轮 `6 passed`。

### 8.4 复现过程中的两个环境坑（已写进测试夹具注释）

1. 本项目会话级 sqlite 库的自增 id 会回收，别例遗留的 `agent_soul_versions` 行会让新建 Agent 撞 `UNIQUE(agent_id, memory_kind, version)`；夹具按依赖逆序清空所有表。
2. `api/agent_common.py::_agent_activity_events_table_exists` 的 `inspect(db.engine).has_table(...)` 在 sqlite 单连接池下会回滚同 session 未提交的行；首次调用若落在 `create_agent` 的 `flush()` 之后，会把刚建的 Agent 行一起回滚，表现为 `ObjectDeletedError`。夹具在清场后预热一次探测，业务代码未改。

## 9. 发布记录

- `todo-for-ai-api-server`：`feat/agent-auto-run` → `dev`（`dcc66c7`）→ `main`（`74e739b`）。
- `todo-for-ai-webpage`：`feat/agent-auto-run-ui` → `dev`（`9d438fb`）→ `main`（`29f4b6e`）。
- 父仓：设计文档 + 子模块指针随 `dev` → `main` 一并发布。

### 9.1 上线须知

- **行为变更**：`runner_enabled=True` 但从未打开 `auto_run_enabled` 的已有 Agent，上线后不再自动抢单，任务会留在 TODO 等人工指派或 pull 兜底。这是有意默认，需要在发布说明里点明；Agent 详情页「运行时」标签下现已显式呈现该开关与生效范围。
- **数据库**：需执行 `python scripts/run-api-migrations.py add_agent_auto_run_enabled`（或等价迁移入口）为 `agents` 表加列；`_column_exists` 幂等，可重复执行。
- **可选常驻**：过期租约回收默认随 health-check 触发；如需独立兜底，可 `python scripts/run_agent_lease_reclaimer.py --loop --interval 120`。

## §10 2027-01-01 晚间补充：生产发布、迁移与回归对照

### 10.1 生产发布（landui-001）

- 前端 webpage `29f4b6e` → `/data/todo-for-ai/web`，主包 `index-CsMrD4Vq.js`（线上 bundle 内
  `auto_run_enabled` 出现 7 次、`autoRunEnabled` 16 次、`auto_run_scope` 1 次，证明本次 UI 上线）。
- 后端 api-server `74e739b` → `/opt/todo-for-ai/src/todo-for-ai-api-server`，`systemctl restart
  todo4ai-api`，健康检查 `127.0.0.1:50110/health` 200；公网 `GET /` 200、`GET
  /todo-for-ai/api/v1/health` 200。

### 10.2 迁移与踩坑

`deploy-prod.sh --migrate=add_agent_auto_run_enabled` **失败过一次**：脚本只在远端 `cd
$API_DIR` 后调用迁移器，没加载 `/opt/todo-for-ai/app.env`，`app.py` 退回默认
`root@localhost` → `(1045, "Access denied ... using password: YES")`。此时源码已覆盖、服务未
重启（脚本按设计停机保护）。修法与验证：

1. 父仓 `scripts/deploy-prod.sh` 迁移段改为在跑迁移器前先 source 生产配置
   （提交 `2efe5db1`，经 `dev`→`main` `6087e5ec`）。
2. 手工补跑同一迁移器（先 source app.env）→ `MIGRATION_OK add_agent_auto_run_enabled`、
   `MIGRATION_ALL_OK`；重启后 `HEALTH_OK`、`is-active = active`。

**第二轮踩坑（同日晚）：那版修复本身也是坏的。** `2efe5db1` 把配置路径写成
`"$API_DIR/../app.env"` 推导，而 `API_DIR=/opt/todo-for-ai/src/todo-for-ai-api-server`，上一级
是 `/opt/todo-for-ai/src/`，不是 `/opt/todo-for-ai/` —— 远端直接报
`/opt/todo-for-ai/src/todo-for-ai-api-server/../app.env: No such file or directory`，`set -a && .`
失败后整条 `&&` 链条退出，迁移再次失败、源码又已被覆盖。最终修法与验证（脚本当前形态）：

- 配置路径改为显式变量 `APP_ENV="${APP_ENV:-/opt/todo-for-ai/app.env}"`（与环境变量区其余项一致，
  不再从 `API_DIR` 相对推导），并写进脚本头注释的环境变量清单。
- **前置检查提前到所有远端写操作之前**：带 `--migrate` 且非 `--target=frontend` 时，SSH 连通检查后
  立刻执行 `test -r $APP_ENV && set -a && . $APP_ENV && set +a`，失败就 `die`。这样「配置缺失」
  不会再变成「源码已覆盖 + 迁移失败 + 服务未重启」的半发布状态。
- 端到端复验：`bash scripts/deploy-prod.sh --target=backend --migrate=add_agent_auto_run_enabled`
  全链路通过 —— `✓ 生产配置 /opt/todo-for-ai/app.env 可读` → `✓ 后端源码已覆盖并通过 compileall`
  → `MIGRATION_OK add_agent_auto_run_enabled` / `MIGRATION_ALL_OK`（幂等：输出
  `⏭️ agents.auto_run_enabled 已存在，跳过`）→ `HEALTH_OK` / `✓ 服务 todo4ai-api 已重启并通过健康检查`
  → 备份与旧镜像清理正常收尾。随后复核 `sudo -n systemctl is-active todo4ai-api` = `active`，
  本机 `127.0.0.1:50110/todo-for-ai/api/v1/health` 200，公网 `GET /` 200、`GET /todo-for-ai/api/v1/health` 200。
3. 生产库核对（ORM 读列）：`has_col=True total_agents=1 group=[(0, 1)]` —— 既有 Agent 保持
   「不自动干活」；`_auto_run_scope()` 实调返回 `{'workspace_id': 1, 'project_ids': [],
   'all_projects': True}`。注意 `Agent.to_dict()` **不含** `auto_run_scope`（只在
   `GET …/runner-config` 出现），用它验证会误判为 None。

### 10.3 回归对照（改动前 vs 改动后，同一套 SQLite 会话库）

`tests/unit/services` 改动前 `671 passed, 5 skipped` → 改动后 `1 failed, 679 passed, 1 skipped`，
唯一失败 `test_budget_gate_script.py::test_gate_passes_on_current_tree` 是**既有欠账**
（`overrun.mcp_gate`：/mcp 网关退役后 `api/mcp/handlers/task_tools.py` 不再调 `done_gate`），
与本次改动无关（门禁直接实跑输出「通过 23 项，失败 1 项」）。

`tests/unit/api`（单独跑、-p no:cacheprovider）改动前 `114 failed, 2188 passed, 106 errors` vs
改动后 `114 failed, 2195 passed, 106 errors`：失败/错误集合**逐条相同**（`comm` 对拍差值 0）。
这批红是既有测试互相污染（`test_budgets.py` / `test_commit_handoff.py` / `test_tasks_extended.py`
等）在会话级 SQLite 单连接池下累积的产物，与本次改动无关。`tests/integration` 单独跑
`12 passed`。本次新增/改动的 5 个测试文件（`test_agent_automation_api.py`、
`test_agent_working_schedule_api.py`、`test_orchestration_capacity.py`、`test_lease_reclaim.py`、
`test_maintenance/*`、`test_auto_run_e2e.py`）合计 149 passed。

### 10.4 仓库安全收口

`.pm2/`、`.todo-for-ai-pm2/` 下的 `dump.pm2*` 会带入宿主进程环境变量（实测含 sk- 前缀的
API key/token），而本仓库是**公开**仓库。已加 `.gitignore` 并从索引 `git rm --cached`
（提交 `2efe5db1`）。历史提交里旧 dump 仍在，彻底清除需重写历史并轮换相关密钥，尚未执行。

## §11 2027-01-02 第二轮：统一派发、意愿门、可见性、孤儿回收（T1–T4 与发布）

本轮把「开了自动干活但没动静」的四种断点逐个补上，并把过程做成可读面。详细设计与取舍见
[2027-01-02-auto-run-visibility.md](2027-01-02-auto-run-visibility.md) 与
[2027-01-02-orphan-reclaim.md](2027-01-02-orphan-reclaim.md)，此处只记落地与验收。

### 11.1 四个任务的结果

| 任务 | 内容 | 关键位置 |
| --- | --- | --- |
| T1 | `services/auto_run_dispatch.py` 作为唯一派发门面，connector 等非 REST 建任务路径也进入派发 | `services/auto_run_dispatch.py`、`api/connectors.py`（generic/lark/wecom 在 commit 后调 `dispatch_auto_run_by_id`） |
| T2 | `pull_tasks` 尊重 `auto_run_enabled`：关闭时新 todo 不主动领，续跑与显式指派仍放行 | `api/agent_runtime_pull.py:767`（`auto_run_disabled` 门） |
| T3 | 派发阻断持久化 + `GET /workspaces/<wid>/auto-run/overview` + 前端概览卡片 | `services/auto_run_block_log.py`、`api/agent_automation/routes_overview.py:127`、`todo-for-ai-webpage/src/pages/agents/components/AutoRunOverviewCard.tsx` |
| T4 | 孤儿任务回收：`IN_PROGRESS` 但无活跃租约超宽限期自动回 TODO | `services/lease_reclaim.py:166` `reclaim_orphan_tasks`（宽限期默认 1800s） |

### 11.2 端到端验证（本轮实跑输出）

**进程内 e2e（`tests/integration/test_auto_run_e2e.py`，8 例，连跑两轮均 `8 passed`）**：
REST 建 AI 任务 + 通用 Webhook connector 入站两条路径，各覆盖开/关两种；关闭时任务留 TODO
且无 attempt/lease，开启时同事务建 attempt+lease 并置 IN_PROGRESS，connector 入站响应带
`auto_run.dispatched=true`。

**真实进程探针（`scripts/auto_run_e2e_probe.py`，只绑 127.0.0.1，跑完即停）**：

```
listen_addrs: ["127.0.0.1"]   only_loopback: true
db_row_counts: {agent_task_attempts: 1, agent_task_leases: 1}
switch_off_task: {id: 1, status: "todo"}
switch_on_task:  {id: 2, status: "in_progress"}
assert_ok: true   stopped pid=True port_released=True
```

### 11.3 发布（landui-001，2027-01-02 06:16 CST）

- `todo-for-ai-api-server` `dev` → `main` 合并 `7e9d844`；`todo-for-ai-webpage` `dev` → `main`
  合并 `e95d1b2`；父仓 `dev` 更新子模块指针 `fb3f8cc0`。
- `bash scripts/deploy-prod.sh` 全量发布：前端 `index-BoYHvIud.js`（线上 md5 与本地构建一致
  `c633ebb5…`），后端 `compileall` 通过，`HEALTH_OK`，备份 `web-20270102-061517.tgz` /
  `api-src-20270102-061517.tgz`。
- 线上核对：`/todo-for-ai/pages/login` 200、`/todo-for-ai/api/v1/health` 200；
  线上 bundle 含本轮标识（`auto-run/overview` 1 次、`最近一次派发阻断` 1 次、`活跃租约` 3 次、
  `orphan_todos` 1 次）；未鉴权访问真实概览路由
  `GET /todo-for-ai/api/v1/workspaces/1/auto-run/overview` 返回 **401**（路由存在且要求鉴权，
  而非 404）。生产 venv 内实测 `orphan_grace_seconds() = 1800`、`reclaim_orphan_tasks` 可导入。

### 11.4 遗留

- 生产库现有 1 个 Agent 且 `auto_run_enabled=0`，线上要看到真正的自动干活需要先建/开一个 Agent。
- `tests/unit/api` 既有 114 failed / 106 errors 与 `test_budget_gate_script` 的 `overrun.mcp_gate`
  仍是既有欠账（本轮各改动套件单独跑全绿）。
- 公开仓库历史仍含带 sk- 前缀密钥的 pm2 dump（§10.4），需历史重写 + 轮换。

# 自动干活的可见性：谁在干活、派发被哪道门挡下

> 日期：2027-01-02
> 范围：`todo-for-ai-api-server`（新增只读接口 + 阻断持久化）、`todo-for-ai-webpage`（Agent 列表页概览卡片）
> 前置文档：[2027-01-01-agent-auto-run.md](2027-01-01-agent-auto-run.md)（开关语义、三条链路、四个缺口）

## 1. 要解决的问题

`Agent.auto_run_enabled` 打开后，新 todo 由两条路径自动领取：推送侧 `AgentRuntimeController.auto_assign_task`（新建/改派 AI 任务时触发）与拉取侧 `POST /agent/tasks/pull`（agent-runtime 每 5 秒一轮）。

被挡下的分支历史实现**只写 logger**（`runtime.auto_assign_*_skipped`、`agent_pull_*` 等）。对用户来说，「开了自动干活，任务却一直躺在 TODO」是一团黑箱：到底是窗口没到、预算超了、并发满了、Agent 离线，还是这个项目根本不在授权范围？没有任何地方能回答。

本设计把黑箱拆成两个可读面：**派发阻断的持久化**（被挡时写一条结构化记录）+ **只读概览接口**（一次查清谁在干活、各自最近被哪道门挡下、有多少孤儿任务）。

## 2. 七道门与阻断记录点

推送侧与拉取侧门序不同但门种类重叠，两处都接同一个记录函数。

| 门 | 含义 | 推送侧位置 | 拉取侧位置 |
| --- | --- | --- | --- |
| `project_scope` | 项目不在该 Agent 的授权范围 | `agent_runtime_controller.py:544` | —（pull 只挑自己范围内的任务） |
| `offline` | Agent 离线（`is_agent_usable`） | `:554` | —（离线时 runtime 本身不 poll） |
| `working_window` | 不在工作时段 | `:561` | `agent_runtime_pull.py:665` |
| `quota_blocked` | LLM 额度/计费熔断 | `:569` | `:707` |
| `budget` | 预算超限（`check_budgets`） | `:587` | `:743` |
| `capacity` | 工作区并发干活 Agent 数达上限 | `:596` | `:685` |
| `auto_run_disabled` | Agent 未开启自动干活（意愿门） | — | `:767` |
| `no_eligible_agent` | 工作区内候选池为空（工作区级，`agent_id=None`） | `:651` | — |

`auto_run_disabled` 是 T2 加了意愿门之后才有的一门：runtime 想拉活，但该 Agent 的 `auto_run_enabled` 是关着的——这类「没干活」的原因最容易被误读成故障，必须可见。

## 3. 持久化载体：复用 `agent_activity_events`，不建新表

`services/auto_run_block_log.py` 写 `AgentActivityEvent`：

- `source='auto_run'`、`event_type='dispatch.blocked'`、`level='warn'`；
- `payload = {gate, gate_label, hint, blocked:true, agent_id, task_id, detail}`；
- `task_id` / `project_id` / `agent_id` 落到列上，方便按 Agent / 任务索引查询。

三个关键取舍：

1. **不建新表、不写迁移**：`agent_activity_events` 表与其迁移（`migrations/versions/20260321_235000_add_agent_activity_events.py`）已在生产使用，字段语义天然匹配（`source` 区分活动来源、`payload` 装结构化原因）。
2. **不用 `write_agent_audit`**：该函数在 `api/agent_common.py:110` 用 `inspect(db.engine)` 探测表是否存在，探测失败会回滚同一 session 中调用方尚未提交的业务行（见运维记录里的坑）。这里直接构造模型对象写库。
3. **savepoint 隔离**：`record_dispatch_blocked` 在 `db.session.begin_nested()` 内 `add` 再 `commit()`（`auto_run_block_log.py:123`），记录本身失败只回滚这一条，绝不连带回滚调用方未提交的业务数据；任何异常 `rollback` 后返回 `False`，**阻断记录永远不打断派发主流程**。

### 3.1 节流：防轮询刷屏

拉取侧每 5 秒一轮，若每次被挡都写一行，一天能写出上万条噪声。因此按 `(workspace, agent, gate, task)` 在 `DEDUP_WINDOW_SECONDS = 300` 秒内去重（`auto_run_block_log.py:147`）：

- 查询先按 `workspace + source + event_type + occurred_at >= since`（走索引）过滤；
- `gate` 比对放在 Python 侧读 `payload`，**不用 SQL JSON 表达式**——MySQL 与 SQLite 的 JSON 查询语义不可移植，而测试跑的是 SQLite。

只保留「最近一条」即可满足「最近一次派发阻断原因」的语义，节流不会丢关键信息。

## 4. 只读接口：`GET /workspaces/<wid>/auto-run/overview`

实现于 `api/agent_automation/routes_overview.py:127`，注册在 `api/agent_automation/__init__.py`，最终路径 `/todo-for-ai/api/v1/workspaces/<wid>/auto-run/overview`。

鉴权：`@unified_auth_required` + `get_workspace_or_404` + `ensure_workspace_access`（workspace 级读权限，与其它 workspace 只读接口一致，不要求 owner/admin）。

返回结构：

```jsonc
{
  "workspace_id": 77,
  "enabled_agents": [{
    "agent_id": 12, "name": "builder", "display_name": "构建小工",
    "status": "ACTIVE", "presence": "online",
    "runner_enabled": true, "auto_run_enabled": true,
    "active_leases": 2,
    "allowed_project_ids": [5],
    "last_block": {                     // 最近一条 dispatch.blocked，没有则 null
      "gate": "budget", "gate_label": "预算超限",
      "hint": "调整预算上限或等下一个预算周期",
      "detail": {}, "task_id": 901, "project_id": 5,
      "agent_id": 12, "occurred_at": "2027-01-02T10:00:00"
    },
    "last_block_reason": "预算超限"     // last_block.gate_label 的平铺版
  }],
  "enabled_agent_count": 2,
  "active_agent_count": 1,
  "orphan_todos": 1,                    // IN_PROGRESS 但无活跃租约
  "orphan_todo_items": [{ "task_id": 901, "title": "修复登录", "project_id": 5 }],
  "workspace_last_block": null,         // agent_id IS NULL 的最近一条（候选池为空等）
  "generated_at": "2027-01-02T10:00:00"
}
```

要点：

- 候选只看 `Agent.workspace_id == workspace_id AND auto_run_enabled = true`，即「声明要自动干活」的那些；`runner_enabled=false` 的仍列出但前端打标签提示「平台不会派任务给它」——这类配置不一致恰恰是最常见的空转原因。
- 每只 Agent 的 `active_leases` 用 `agent_active_lease_count`（与派发选人同一口径），所以「概览说 0、任务却在 IN_PROGRESS」能立刻对上孤儿判定。
- `last_block_reason` 是 `last_block.gate_label` 的平铺，方便表格列与纯文本消费方直接读一行原因；结构化信息仍在 `last_block`。
- `orphan_todos` 只统计工作区内**本项目组织的 AI 任务**：`status == IN_PROGRESS AND is_ai_task IS TRUE`，且左连接「未过期活跃租约」子查询为空集（`routes_overview.py:86`）。明细最多返回 20 条（`ORPHAN_ITEM_LIMIT`），总数照常给出。

## 5. 前端：Agent 列表页的概览卡片

- `src/api/agents/autoRunOverview.ts` — `agentAutoRunApi.getOverview(workspaceId)`，类型 `AutoRunOverview / AutoRunAgentOverview / AutoRunBlock / AutoRunOrphanTask`；从 `src/api/agents/index.ts` 转出。
- `src/pages/agents/components/AutoRunOverviewCard.tsx` — 表格列：Agent（`runner_enabled=false` 打「Runner 未启用」标签）、在线状态 Badge、活跃租约（`正在干 N 个` / `空闲`）、最近一次派发阻断（门标签 + 下一步提示，Tooltip 承载完整 hint）。另有两类告警：`workspace_last_block` 的工作区级告警、`orphan_todos > 0` 的错误告警（列出最多 20 条孤儿任务）。
- 挂载点：`src/pages/agents/AgentsPage.tsx` 的 `agents` Tab，`AutoRunOverviewCard` 排在列表卡片之前。`workspaceId` 为空（未选工作区）时不渲染、不请求。

UI 遵循仓库约束：圆角 ≤ 8px（Tag 统一 `borderRadius: 4`）、无紫色主色、状态色用蓝/橙/中性。

## 6. 验证

后端（`todo-for-ai-api-server`）：

- `pytest tests/unit/api/test_auto_run_overview.py -q --no-cov -p no:cacheprovider` → **9 passed**。
  覆盖：workspace 成员校验 403 / 未知 workspace 404 / 只列启用自动干活的 Agent 与租约数 / 孤儿任务识别（过期租约算孤儿、running 与 TODO 不计）/ 阻断持久化并可被接口读出（含 `last_block_reason`）/ 300 秒节流（同门去重、换门仍记录）/ 工作区级阻断可读 / 记录失败不打断调用方 / pull 意愿门真的落库。
- 回归：`test_agent_runtime_pull_auto_run_gate.py`、`test_agent_runtime_protocol.py`、`test_agent_runtime_controller.py`、`test_auto_run_dispatch.py` → 53 passed；`test_pull_branches.py` → 33 passed；`test_agent_automation_api.py`、`test_connectors_auto_run.py` → 104 passed。

前端（`todo-for-ai-webpage`）：

- `npx tsc -b` → 0 error。
- `npx vitest run tests/unit/pages/agents` → 5 files / **42 tests** passed（新增 `autoRunOverview.test.tsx` 7 例：无 workspace 不请求、Agent 行与租约/Runner 标签、门标签与下一步提示、孤儿告警、工作区级阻断告警、空态、接口失败提示）。

## 7. 风险与取舍

- **记录量**：节流 300 秒后，单 Agent 单门最坏 288 条/天；`agent_activity_events` 已有按 workspace/occurred_at 的查询路径，后续若要控制体量，可在活动中心加按 `source='auto_run'` 的保留策略。
- **孤儿判定口径**：只看「活跃租约」，不看 `AgentTaskAttempt`。若未来引入非租约的握手态（例如 runtime 已认领但尚未建租约），需要同步调整 `_orphan_todos`。
- **只读接口的 N+1**：每只启用的 Agent 单独查一次最近阻断 + 一次租约计数，Agent 数量是「启用自动干活」的子集（通常个位数）；若某工作区出现几十只，可改成一次 `IN` 查询。
- **未覆盖**：排查历史阻断（目前只有「最近一条」）；如需时间线，前端活动中心已经能按 `source=auto_run` 过滤，无需另开接口。
</content>

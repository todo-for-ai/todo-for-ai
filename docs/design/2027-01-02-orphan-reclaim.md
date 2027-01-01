# 孤儿任务回收：显示在干活、其实没人干

> 日期：2027-01-02
> 范围：`todo-for-ai-api-server`（`services/lease_reclaim.py`、`api/agents/maintenance.py`、`scripts/run_agent_lease_reclaimer.py`）
> 前置文档：[2027-01-01-agent-auto-run.md](2027-01-01-agent-auto-run.md)、[2027-01-02-auto-run-visibility.md](2027-01-02-auto-run-visibility.md)

## 1. 要解决的问题

租约回收原本只有一条路径：从「`AgentTaskLease` 已过期且仍 active」的记录倒推任务，把租约置 inactive、attempt 标 `ABORTED(LEASE_EXPIRED)`，任务若无其它活跃租约则退回 TODO。

这条路径的盲区是**倒推依赖租约存在**。而下面这些路径会把任务置成 `IN_PROGRESS` 却根本不建租约：

| 来源 | 位置 | 说明 |
| --- | --- | --- |
| 评审驳回 | `api/tasks/routes_review.py:87` | 直接改状态，不经过派发 |
| 委派给 Agent | `api/tasks/routes_delegation.py:47` | 只改 status，不建 attempt/lease |
| goal loop 派发 | `services/goal_loop/dispatch.py:230` | 同上 |
| 旧数据 / 人工改状态 | — | 历史遗留，无从追溯 |

这类任务永远抓不到：概览接口的 `orphan_todos` 一直非空，看板一直显示 Agent「在干活」，实际上没有任何 runtime 在跑它——同一时刻 3 个 Agent 并发上限就被这些幽灵任务占着名额。

## 2. 两条路径的分界

同一模块内并列两个函数，各自处理一种成因，互不改写对方的返回契约：

| 路径 | 函数 | 输入 | 触发条件 |
| --- | --- | --- | --- |
| A 过期租约 | `reclaim_expired_leases` | 过期且 active 的租约 | `expires_at <= now`，立即回收 |
| B 孤儿任务 | `reclaim_orphan_tasks` | `IN_PROGRESS` 任务 | 无「active 且未过期」租约 + 超过宽限期 |

`reclaim_orphan_tasks` 的判定口径刻意只看 **`expires_at > now`** 的活跃租约：已过期但仍 active 的记录由 A 路径负责清理，不属于「真在干活」的证据。同一轮里 B 先把任务回退、A 随后把那条过期租约置 inactive 并把 attempt 标 `ABORTED`，两条路径不冲突，也不会重复写历史（见 §4 幂等）。

为什么不把 B 塞进 A 的返回结构里：A 的返回契约 `{expired_leases, aborted_attempts, released_tasks}` 已被既有测试精确断言（`tests/unit/services/test_lease_reclaim.py` 的 `test_noop_when_nothing_expired` 比对全 0 字典）。B 单列一个函数，返回 `{orphan_released: [...]}`，A 的行为一字不动，已发布语义不受影响；同时 A 的 `workspace_id` 语义保持「按 `AgentTaskLease.workspace_id` 过滤」，B 的 `workspace_id` 语义是「按 `Project.organization_id` 过滤」——两者语义本就不同，混在一个参数里必然踩坑。

## 3. 宽限期取值：默认 1800 秒

判据是 `Task.updated_at <= now - grace`。

取值依据（不是拍脑袋的数字）：

- `services/lease_policy.py` 的 `effective_lease_ttl` 钳制在 **[60, 3600]**，默认 **120 秒**，且可被 Agent 运行时配置或 env `LEASE_DURATION_SECONDS` 上调；
- 真实的派发路径（`controllers/agent_runtime_controller.py` 与 `api/agent_runtime_pull.py:850`）都是**同一事务里**建 attempt + lease 并把 TODO 置 IN_PROGRESS 后一起 commit，不存在「状态已改、租约还没建」的可见窗口；
- `Task.updated_at` 与 `TaskHistory.created_at` 都有 `default=datetime.utcnow`，所以「任务刚更新、历史却很老」这个形态在同一事务里几乎不可能出现。

因此 1800 秒（约为默认 TTL 的 15 倍、也是 TTL 上限的一半）足以覆盖任何正常的派发-建租约时差，不会把正在干活的 Agent 误回收。运维可调：

```bash
ORPHAN_RECLAIM_GRACE_SECONDS=1800   # 默认值；下限被钳制到 60 秒
```

调小会让「刚置 IN_PROGRESS、还没提交租约」的正常路径有被误伤的风险，调大只是让幽灵任务多看板几分钟，所以默认值偏保守。

## 4. 幂等：两道保险

`_release_task_to_todo` 在改状态前做两次判断：

1. **状态门**：`task.status != IN_PROGRESS` 直接返回 `False`，不写任何东西（第二次调用看到的已经是 TODO）；
2. **历史门**：按 `(task_id, field_name='status', changed_by=<actor>)` 查 `TaskHistory`，已存在则不重复写 —— 即使调用方在事务外先改了状态、又让回收器重跑，历史也不会翻倍。

两个 actor 区分成因，便于事后审计：A 路径写 `changed_by='system'`（注释「租约到期，任务已放回 TODO」），B 路径写 `changed_by='system_orphan_reclaim'`（注释含实际使用到的宽限秒数）。

状态变更与 `TaskHistory` 写入在同一事务里，由调用方统一 `commit()`；没有候选时直接 `rollback()`，不留悬挂事务。

## 5. 调用方

| 调用方 | 位置 | 范围 |
| --- | --- | --- |
| HTTP 维护端点 | `api/agents/maintenance.py:169-172` | 按 `accessible_user_project_ids(current_user)` 限定，与 A 路径同范围；响应加 `orphan_reclaimed_tasks` |
| 独立 reaper | `scripts/run_agent_lease_reclaimer.py:26` | 全局（不传 `project_ids`），`--once` / `--loop` 两种模式都会跑 |

`AuditLog` 的触发条件从原来的四项加了 `or orphan_released`，detail 里新增 `orphan_released_tasks`，回收发生时会留下一条可追溯的审计记录而不是只写日志。

## 6. 与概览接口的关系

`GET /workspaces/<wid>/auto-run/overview` 的 `orphan_todos` 字段（见 [2027-01-02-auto-run-visibility.md](2027-01-02-auto-run-visibility.md)）就是 B 路径的**待办清单**：它列出「现在正被误判为在干活」的任务。B 路径每跑一轮，这个列表就该相应变短——两者是同一个问题的「读数」与「修复动作」。

## 7. 验证

```
cd todo-for-ai-api-server
/home/cc11001100/.local/bin/pytest tests/unit/test_maintenance -q --no-cov -p no:cacheprovider
# 14 passed（原 8 例 + 新增 6 例）

/home/cc11001100/.local/bin/pytest tests/unit/services/test_lease_reclaim.py -q --no-cov -p no:cacheprovider
# 5 passed（A 路径重构后无回归）
```

新增用例（`tests/unit/test_maintenance/test_orphan_reclaim.py`）：

| 用例 | 覆盖 |
| --- | --- |
| `test_releases_orphan_task_past_grace` | 超期孤儿回 TODO + 写历史 |
| `test_keeps_orphan_inside_grace_window` | 宽限期内不动 |
| `test_keeps_task_with_live_lease` | 有活跃租约不动 |
| `test_reclaim_is_idempotent` | 第二次返回 `[]`、历史仍 1 条 |
| `test_scope_limits_and_empty_scope_is_noop` | 项目范围限定、空范围不退化全量、组织限定 |
| `test_health_check_endpoint_reclaims_orphan` | HTTP 端点真实触发并回传 id |

## 8. 已知风险

- **误伤窗口**：若将来出现「先 commit 状态、后建租约」的派发实现，且两步间隔超过宽限期，B 路径会把它回收。缓解：宽限期默认远大于租约 TTL 上限的一半，且派发实现改事务边界时应同步复核本节。
- **范围口径**：HTTP 端点用调用者的可见项目做范围，独立 reaper 用全局。多租户部署下若只跑 HTTP 路径，reaper 视角的孤儿会一直留着（反之亦然）——部署时两者都要有。
- **不回收 TODO/其它状态**：只处理 `IN_PROGRESS`。`BLOCKED`、`REVIEW` 等状态下的无租约任务是正常形态，不在此列。

# Personal Agent（个人代理）现状与架构取舍

> 评审日期：2026-12-16 · 运行时接入：2026-12-17
> 相关提交：后端 `c6ccf38`、前端 `c775d38`；运行时接入见下文 §7

平台为每个用户提供一个 Personal Agent：它是 owner 的私人执行体，持有个人人格与偏好记忆，
可代表 owner 与其他用户的 Personal Agent 协作（私信、任务委托）。本文记录它的实际成熟度、
已修的缺陷，以及「是否该拆成独立 GitHub 仓库」的结论。接口细节见 [API.md](./API.md#personal-agent)。

## 1. 现在能做什么（均已实测）

| 能力 | 行为 |
|---|---|
| 身份与人格 | `GET /agents/personal` 幂等创建 Agent 本体（`kind=assistant`）与 profile；后加入组织时自动回填工作区，已有绑定不隐式切换 |
| 个人记忆 | 复用 USER 作用域记忆（组织硬边界），支持检索、写入、软删；同内容重复写入幂等 |
| 同侪发现 | 只返回与当前用户有共同活跃组织的其他用户代理；跨组织私信 403 |
| 私信 | 持久化到收件箱，带未读状态、按对端过滤、分页回溯；在线时 SSE 推送 + Notification + AuditLog |
| 任务委托 | `pending → accepted/declined/cancelled`；只有受托方本人能决策；接受时才创建 `TaskAssignment` + `AgentRun`，并按需补建 `CrossProjectAgent` 授权 |
| 委托策略 | 创建时强制：来源白名单/黑名单、工作区白名单、备注必填、待处理上限、活跃分配上限 |
| 运行时收件箱 | `GET /agents/personal/inbox` 一次取回未读私信 + 待处理委托 + 活跃分配 + 游标，只读不消费 |
| 运行时自动接入 | daemon 识别自己是个人代理后轮询收件箱，把 persona / 记忆召回 / 未读私信注入 prompt，任务结束回写已读（见 §7） |

## 2. 代码分布

| 层 | 位置 | 规模 |
|---|---|---|
| 数据模型 | `models/personal_agent.py` + 2 个迁移 | 232 行 |
| 服务层 | `services/personal_agent.py`、`_delegations`、`_messages`、`_inbox`、`_errors` | 1 156 行 |
| HTTP 端点（用户视角） | `api/agents/personal.py` | 532 行 / 17 端点 |
| HTTP 端点（运行时视角） | `api/agent_personal_runtime.py` | 4 端点（`ags_` 会话鉴权） |
| 前端 | `todo-for-ai-webpage/src/api/personalAgent.ts` + `pages/PersonalAgent.tsx` + `pages/personal-agent/*` | 1 822 行 |
| MCP | `todo-for-ai-mcp/src/api-client/personal-methods.ts` + `handlers/personal-handlers.ts` | 471 行 / 15 工具 |
| agent-runtime | `src/runtime/personal_agent_runtime.py` + `platform_client` 3 个方法 + 执行器注入 | 已接入（见 §7） |

## 3. 实测暴露的缺陷

### 已修复（2026-12-16）

1. **上下文包的记忆召回恒为空** — `memory_store.recall()` 返回 dict（`scope_label/title/snippet`），
   `context_bundle` 却按对象访问 `.kind` / `.score`，`AttributeError` 被 `except` 吞成 warning。
   任何用户打开「记忆召回」都看不到东西，也没有任何报错。
   回归用例：`test_context_recall_returns_memory_hits`。
2. **遗忘后用相同内容重新记忆会静默丢失** — `remember` 去重只查有效行，但软删行仍占用
   `dedupe_key` 唯一索引；重新写入既拿不回旧行、也建不了新行。
   修复为命中软删行时复用并置回有效。回归用例：`test_forgotten_memory_can_be_remembered_again`。
3. **前端从不给上下文接口传关键词** — 后端只在带 `query` 时召回，前端恒传 `undefined`。
   现在记忆搜索框回车会同时刷新记忆列表与召回命中，清空搜索框则明确关闭召回。
   回归用例：`todo-for-ai-webpage/tests/unit/pages/personalAgentRecall.test.tsx`。

### 尚未处理

4. **没有独立设计文档** — 委托生命周期、记忆边界、权限模型只写在代码注释里（本文与 §7 已补上主要线索）。
5. **委托的自动接单仍依赖 owner 决策** — `auto_accept_delegations` 由平台在创建时直接接受；
   已接入的运行时只「看见」待处理委托，不会替 owner 自动决定。
6. **运行时只读注入，不主动回复私信** — 私信注入 prompt 后 Agent 可以选择处理，
   但「收到即自动回一条」不在当前设计内（避免代理互相刷消息）。

> 2026-12-17 更新：agent-runtime 已接入个人代理收件箱与上下文注入，见 §7。

## 4. 是否拆成独立 GitHub 仓库

**结论：不拆。** 拆仓的价值来自独立发版节奏、独立生命周期与独立团队边界，逐条对照后当前都不成立：

- 个人代理与 `agents`、`TaskAssignment`、`AgentRun`、`CrossProjectAgent`、`AgentMemory`、
  `OrganizationMember` 同库同 ORM。拆出后端要么带整套模型与迁移（等于复制平台），
  要么退回纯 HTTP 客户端（只剩 `api/agents/personal.py` 那层薄壳）。
- 本仓库没有插件化/模块扩展点，拆出去后三处实现更难保持同步。
- 运行时接入后它依赖平台的任务派发、Agent 会话鉴权与记忆作用域，耦合反而更深。

重新评估的触发条件（三者任一）：

1. ~~运行时已接入并稳定运行~~：✅ 2026-12-17 已接入（§7），但「代理自己处理委托」仍依赖 owner 决策，
   这条只算部分成立；
2. 出现独立生命周期需求（自己的数据库 / 部署单元 / 发版节奏）——此时按**独立服务**切，而非按文件切；
3. 对外发布为独立产品，不再依赖平台的认证、任务与记忆模型。

## 5. 建议的下一步

1. ~~**接运行时**~~：✅ 2026-12-17 完成，见 §7。
2. **补设计文档**：把委托生命周期、记忆边界与权限模型搬进 `docs/`。
3. **补端到端用例**：把 provision → 记忆 → 私信 → 委托 → 收件箱的完整链路固化成仓库内测试，
   而不是只测单个端点。

## 6. 验证证据（2026-12-16 / 2026-12-17）

```
端到端脚本     32/32 通过   （provision、记忆、私信、委托、收件箱、禁用态）
后端单测       24 passed     （原 22 + 新增召回/重记忆 2 条）
后端运行时接口 12 passed     （test_agent_personal_runtime_api.py）
记忆模块单测   46 passed
MCP 单测       16 passed
运行时单测     21 passed     （personal_agent_runtime 14 + 注入接线 7）
前端单测       403 passed    （1 条主题用例并行下超时，单跑通过，属既有 flaky）
页面冒烟       10/10 页面无崩溃
类型检查       tsc 通过；架构审计 PASS
```

## 7. 运行时接入（2026-12-17）

**为什么需要两套端点**：运行时用 `agk_` 换 `ags_` 会话令牌（`agent_session_required`），
而用户侧的个人代理接口走用户 JWT / API Token（`unified_auth_required`）。运行时没有用户身份，
所以新增了运行时视角的端点，身份由会话里的 `agent.id` 反查 profile：

| 端点 | 作用 |
|---|---|
| `GET /agent/personal/inbox` | 运行时轮询包（未读私信 + 待处理委托 + 活跃分配 + 游标），只读 |
| `GET /agent/personal/context?query=` | persona + 个人记忆召回（带 query 才有召回） |
| `POST /agent/personal/messages/read` | 确认已消费的私信（`message_ids` 或 `all`） |
| `POST /agent/personal/messages` | 以本代理身份发给另一个 Personal Agent |

安全边界：普通 Agent 即使会话有效也拿不到数据（404）；禁用个人代理会连带把 Agent 置 DISABLED，
会话直接 401；跨工作区私信 403。

**运行时侧**（`agent-runtime/src/runtime/personal_agent_runtime.py`）：

- 平台 pull 的 `agent_profile.personal_agent` 是唯一开关。普通 Agent 该字段为 `null`，
  已实测 0 次个人代理请求、prompt 与改造前逐字一致。
- 每 `PERSONAL_AGENT_POLL_INTERVAL_SECONDS`（默认 10s）轮询一次收件箱，
  `PERSONAL_AGENT_INBOX_ENABLED=false` 可整体关闭。
- 执行任务时把三段追加进 prompt（在用户留言之后）：**个人代理身份**（名称 + persona）、
  **相关个人记忆**（用任务标题 + 正文前 200 字做 query，最多 5 条）、
  **未读私信**（最多 5 条）。
- 任务结束（成功/失败/取消都走 `finally`）把本轮注入过的私信回写已读；
  回写失败只记 warning 并保留游标，下轮重读（at-least-once，不静默丢消息）。
- 任何一步失败都降级为空串：注入是增强，不能让任务因召回服务异常而失败。

**实测证据**（隔离实例 + 真实 daemon）：

```
daemon 日志     personal_agent.identity profile_id=1 / inbox unread=1
                platform.personal_context_fetched has_query=True
引擎收到的 prompt 含「个人代理身份 / 相关个人记忆 / 未读私信」三段，
                记忆命中「部署偏好：先跑 smoke:pages」，私信内容原文在内
回写已读         msg read_at 与 task completed 同一秒；第二轮任务只注入新私信，不重放已读的
普通 Agent      0 次个人代理请求，prompt 无个人代理段落
```

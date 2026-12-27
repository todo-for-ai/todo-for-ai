# Personal Agent（个人代理）现状与架构取舍

> 评审日期：2026-12-16 · 运行时接入：2026-12-17 · 独立仓库/接口化：2026-12-17
> 相关提交：后端 `c6ccf38`、前端 `c775d38`；运行时接入见 §7；
> 独立包与接口契约见 §8（实现已迁出至 `todo-for-ai/personal-agent-backend`）
>
> 2026-12-23 更名：`personal-agent` → `personal-agent-backend`，
> `nova` → `personal-agent-client`（GitHub 与本地目录同步更名）；
> Python 包名 `personal_agent` / 分发包 `personal-agent` 与命令行 `nova` 保持不变。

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
| 数据模型（宿主 ORM 契约） | `models/personal_agent.py` + 2 个迁移 | 232 行 |
| **接口契约 + 默认实现** | **独立仓库 `todo-for-ai/personal-agent-backend`**（`contracts` / `registry` / `memory` / `remote` / `platform`） | 约 2 000 行 |
| 宿主适配 | `api/personal_agent_host.py`（绑定 ORM/记忆、认证映射、SSE/审计 hooks） | 约 130 行 |
| 兼容薄壳 | `services/personal_agent*.py`（旧 `pa.*` 调用面转发） | 约 200 行 |
| HTTP 端点（用户视角） | `api/agents/personal.py`（21）+ `personal_chat.py`（11）+ `personal_agent_attachments.py`（4） | 36 端点（`unified_auth_required`） |
| HTTP 端点（运行时视角） | `api/agent_personal_runtime.py` | 4 端点（`ags_` 会话鉴权） |
| 前端 | `todo-for-ai-webpage/src/api/personalAgent.ts` + `pages/PersonalAgent.tsx` + `pages/personal-agent/*` | 1 822 行 |
| MCP | `todo-for-ai-mcp/src/api-client/personal-methods.ts` + `handlers/personal-handlers.ts` | 384 + 272 行 / 19 工具（含 chat 与提醒） |
| 跨端 E2E | `scripts/e2e_personal_agent.py`（父仓库） | 见 §「跨端一致性 E2E」 |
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

## 4. ~~是否拆成独立 GitHub 仓库~~ 已拆（2026-12-17，见 §8）

> 原结论「不拆」已被推翻：拆法不是「按文件拆」，而是**接口契约 + 多实现**。
> 平台内的业务规则、表结构原样不动，抽走的是「能力面」。详见 §8。

<details><summary>原始论证（保留作历史）</summary>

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

</details>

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

## 8. 独立仓库与接口化（2026-12-17）

**位置**：`todo-for-ai/personal-agent-backend`（原 `personal-agent`，新建独立仓库；平台内源码包名 `personal_agent`）。

**拆法**：不是把 `services/personal_agent*.py` 原样搬走，而是把「个人代理能力」
抽象成接口，平台实现作为其中一种：

```
src/personal_agent/
├── contracts.py   零框架依赖的数据契约 + PersonalAgentService Protocol
├── registry.py    按名字装配实现：platform / remote / 自定义
├── memory.py      内存实现（兼作契约探针）
├── remote.py      独立 HTTP 服务客户端（把实现换成独立部署的服务）
└── platform/      Flask + SQLAlchemy 宿主适配（默认实现）
```

| 实现 | 依赖 | 数据 | 用途 |
|---|---|---|---|
| `platform` | Flask + SQLAlchemy | 宿主 ORM 直连，**零迁移** | 本平台（默认） |
| `remote` | requests | 远端自持（自己的表与迁移） | 将来独立部署 |
| `memory` | 无 | 进程内 | 测试/demo/契约对拍 |
| 自定义 | 任意 | 任意 | 别的产品形态 |

**平台侧变化**：

- 实现逻辑全部移入独立包；`services/personal_agent*.py` 退化为兼容薄壳（旧
  `from services import personal_agent as pa` 仍可用）；
- `api/personal_agent_host.py` 负责绑定（`bind(db, models, memory_store)`）、
  认证上下文（用户 JWT → `CallerContext`；agent 会话 → owner）、SSE/审计 hooks、
  契约错误 → `ApiResponse` 形状；
- `api/agents/personal.py` / `api/agent_personal_runtime.py` 只保留路由与报文形状；
- `requirements.txt` 引入 `personal-agent`（v0.1 时代为 git 引用；v0.2 起改为
  仓库内 vendored wheel，见下文「依赖方式变更」）。

**契约要点**（完整见独立仓库 `docs/CONTRACT.md`）：

- 所有跨层数据都是 dataclass（`AgentIdentity` / `Message` / `Delegation` /
  `ContextBundle` / `InboxBundle` …），带 `to_dict()`；
- 统一错误类型 `PersonalAgentError(code)`，错误码稳定映射到 HTTP；
- owner 由实现决定，鉴权方式属于宿主/实现，不属于契约；
- 新实现只需满足 `PersonalAgentService` Protocol；`memory.py` 是契约探针。

**验证证据（迁移当日）**：

```
独立包测试          45 passed   （契约/内存/remote/HTTP 形状/平台实现/兜底记忆）
个人代理用户 API    24 passed   （tests/unit/api/test_personal_agent_api.py）
运行时个人代理 API  12 passed   （tests/unit/api/test_agent_personal_runtime_api.py）
示例               in_memory_demo / flask_platform_demo 均跑通
架构审计           无新增分层违规（宿主适配放在 api 层，services 不 import api）
```

**遗留**：

- 独立仓库尚未推送远端（本地已提交；v0.2 起宿主改用 vendored wheel）；
- `remote` 实现已就绪但未在生产接入；接独立服务时先把它自己的表/迁移落地；
- 前端/MCP 仍是 HTTP 客户端，不需要改动（路径与报文完全兼容）。

---

# v0.2：从「协作骨架」到「助手」（2026-12-18）

v0.1 的个人代理会协调、会收发私信，但不能跟 owner 说话。v0.2 按
Grok / Meta AI 这类个人助手的产品形态补齐了对话本体，并让话能变成动作。

## 名字与独立客户端（Nova，2026-12-18）

个人助手有了自己的名字：**Nova**。它有独立的 Rust 仓库
`todo-for-ai/personal-agent-client`（原 `nova`；`https://github.com/todo-for-ai/personal-agent-client`，私有），提供
**CLI** 与 **GUI** 两种形态
（对应 Claude Code CLI / Desktop 的产品思路）：

| 形态 | 二进制 | 说明 |
|---|---|---|
| CLI | `nova` | 终端 REPL：逐字流式、思考折叠、工具轨迹、`/` 命令 |
| GUI | `nova-gui` | Tauri 桌面窗口，单文件零外部依赖 UI |

两种形态共享 `nova-core`：API 客户端、字节级 SSE 解析、数据模型都是同一份
Rust 代码，只有呈现不同。

实测：release CLI 7.1MB / GUI 14MB；CLI 冷启动 <1ms；SSE 解析 172 MB/s、
218 万帧/秒（64 字节最坏分包）。

## 形态

- **入口**：前端一级菜单「助手」→ `/personal-agent/chat`；左侧会话线程
  （普通对话 / 按任务 / 每日提醒），右侧气泡 + 工具轨迹（悬浮看结果与错误）。
- **到点提醒（v0.2.2）**：助手能用 `set_reminder` 设提醒；到点由调度线程变成一条
  助手消息 + 站内通知 + SSE 推送，并落回用户当时说话的会话。`daily` 自动顺延。
- **流式（v0.2.1）**：`POST /agents/personal/chat/stream` 边走边说——正文逐字、
  思考摘要折叠可看（流式中显示「正在思考…」）、工具先以 pending 出现再回填结果。
  流式开工前同样过限流/预算护栏，不绕开预算。
- **架构**：契约与领域逻辑在独立包 `personal-agent` v0.2
  （`contracts_chat.py` + `platform/chat_service.py`）；本仓库只做三件适配：
  LLM 端口（`api/personal_agent_chat_host.py`：走平台自带模型，同一套限流/
  预算/审计）、工具宿主（建/改/列任务 + 服务器时间 + 收件箱/记忆）、SSE 推送。
- **具体行为**：先落库再调模型（模型故障时助手消息 `status=failed` 留原因）；
  工具循环最多 4 轮且全程留痕；digest 把收件箱要点整理成一条助手消息，
  同日同摘要去重；后调度器（`PERSONAL_AGENT_DIGEST_INTERVAL`，默认关闭）。

## 验证证据（2026-12-18 实测）

```
独立包测试                 64 passed
宿主个人代理 API           53 passed（用户 24 + 运行时 12 + 对话 17）
AI/记忆/设置相关回归       174 passed
前端 vitest               402/404（2 例为全量并发超时，单跑均通过）
前端生产构建               ✓ built（tsc + vite）
真浏览器页面冒烟           11/11 页无崩溃（含新聊天页）
真实模型 E2E               浏览器发话 → current_time/update_task/list_my_tasks/
                          create_task → 数据库落库 → 页面显示工具标签与回复
冷启动（无 PYTHONPATH）     建组织/项目 → provision → 真实对话 → digest 自动推送
```

## 仓库位置

`personal-agent` 独立仓库已推远端：`https://github.com/todo-for-ai/personal-agent-backend`
（私有，默认分支 `main`，tag `v0.2.1` 指向 `d6a4945`）。

## 依赖方式变更（重要）

`gh repo view` 证实 `todo-for-ai/personal-agent-backend` 远端**尚不存在**，原来的
`git+https://…@v0.2.0` 引用会让镜像构建与干净环境 `pip install` 直接失败。
现改为仓库内 vendored wheel：`todo-for-ai-api-server/vendor/personal_agent-0.2.1-py3-none-any.whl`，
`requirements.txt` 用裸相对路径，两个 Dockerfile 都 `COPY vendor/ → /app/vendor`。
升级流程：包仓库打 tag → `pip wheel --no-deps -w vendor` → 提交新 wheel 并同步
requirements 的文件名（装好后要 force-reinstall，否则 site-packages 里还是旧版；
本轮踩过：端点报 `has no attribute stream_reply`）。

## 剩余缺口

- 包仓库仍无远端，wheel 只能手工重建；`remote` 实现仍未生产接入；
- **JWT refresh token 修复（2026-12-21）**：flask-jwt-extended ≥4.6 要求 `sub` 为
  字符串，平台此前用 int 签发，导致 `/auth/refresh` 恒 401——**全平台令牌续期失效**。
  已在 `JWTManager` 注册 `user_identity_loader` 统一转 str；Nova 客户端据此实现
  自动续期（过期后自助换新并落盘）。
- 流式用量写进审计缓冲（批量落库，不占额外连接）；
- 连接池已从 `size=5/overflow=0` 上调到 `20/20`（可用 `SQLALCHEMY_POOL_SIZE`
  / `SQLALCHEMY_MAX_OVERFLOW` 覆盖）：此前任何并发 >5 的请求都会 500；
- 提醒与 digest 调度仍是单进程；
- 主动推送只支持单进程（多 worker 需外部 cron 打 digest 端点）；
- 还没有语音；MCP 工具面已补齐对话与提醒（见下文「跨端一致性 E2E」与 MCP 章节），
  多模态图片已落地（见下节，image_url 段 + 自动降级）；
  任务「删除/对外发送」类不可逆动作只有提示词层面的确认约束。

## 附件上传（2026-12-27）

宿主侧新增 `POST/GET/DELETE /agents/personal/attachments`（`todo-for-ai-api-server/api/personal_agent_attachments.py`）：

- multipart 字段 `file`，单文件 ≤10MB；白名单：图片 `png/jpg/webp/gif/bmp`、
  `pdf`、纯文本与源码 `txt/md/json/csv/py/ts/html/…`。扩展名 + 魔数双重校验，
  空文件 / 超大 / 伪装后缀一律 400 且不落盘、不建行。
- 落盘 `uploads/personal/<user_id>/<yyyymm>/<uuid><ext>`（可用环境变量
  `PERSONAL_AGENT_UPLOAD_ROOT` 覆盖根目录）；每用户保留 500 条，超出懒淘汰最旧。
- 正文抽取：纯文本直读，PDF 用 `pypdf` 读前 60 页；截断 20k 字符存
  `text_excerpt`（抽取失败不阻断上传，模型会被告知「未能抽取正文」）。
- 下载只按 `(id, user_id)` 取行，他人一律 404；`?download=1` 走附件下载。
- 对话接入：chat 的 `attachments` 传 `{type: "file_ref"|"image", id}`（或把上传
  返回的 `attachment_ref` 整个塞进去）即可，正文由服务器读盘补进上下文——
  客户端**不能**伪造 `text_excerpt`。契约层 `attachments_as_context` 会把
  `file_ref` 渲染成「[附件] 文件#id，name（mime）。正文：…」。

## 多模态看图（2026-12-27）

图片不再只是「文件名进上下文」，而是真的以 `image_url` 段发给模型：

- **契约层**（`personal_agent.platform.chat_service`）：`image_segments()` 把
  带 `image_url`（`data:image/<mime>;base64,...`）的 `image` 附件转成
  `{'type':'image_url','image_url':{'url':...}}` 段，和文本段一起构成该轮 user
  消息的 content 数组。限制：**单张 ≤2MB、单轮最多 4 张**；超限的图不发段，
  但在 `attachment_context` 里写明「[图片] 名字（本轮未发送：超过单张 2MB /
  单轮 4 张上限）」，模型不会假装看过。
- **历史折叠**：只有**最近一轮**的用户消息带 `image_url`；更早轮次一律回落
  成 `[图片] 名字` 文本占位。二进制**不落库**（落库前 `_persistable_attachments`
  剥掉 `image_url`/`data_uri`），避免每轮重传 base64 撑爆上下文与 token 预算。
- **宿主**（`todo-for-ai-api-server/api/personal_agent_attachments.py`）：
  `resolve_ref_for_chat` 读到 `image` 引用时读盘编码成 data URI（>2MB 不编码，
  只保留 `size`）；`PlatformLLMPort._tool_aware_messages` 放行数组 content，
  `complete()`/`stream()` 都支持多模态请求。
- **自动降级**：上游 4xx 明确拒绝图片（错误信息命中 `image_url` / `vision` /
  `multimodal` / `not supported` 等，且不是限流/鉴权）时，端口剥掉 `image_url`
  段、以纯文本重发一次（流式在**首帧之前**判定，避免重复输出），并把
  `multimodal_fallback=True` + `multimodal_fallback_reason` 随结果返回；契约层
  `LLMResult.metadata` 透传，最终落进**助手消息 metadata**，前端/CLI 可以如实
  提示「这一轮模型没看到图」。
- 验证：`todo-for-ai-api-server/tests/unit/api/test_personal_agent_multimodal.py`
  （payload 形状 / 4xx 降级 / 历史折叠 / 2MB 与 4 张边界）与契约层
  `tests/test_chat_service.py`（`test_image_attachment_becomes_image_url_segment`
  等 4 条）。

## 主动推送可观测（2026-12-27）

调度线程早就在推 digest/提醒，但网页此前只能看到「开没开」——推过什么、读了没
全是黑箱。本次补上闭环：

- **推送历史** `GET /agents/personal/push/history?limit=20`（1..100，非法值回落 20）：
  按用户隔离返回最近 N 条主动推送 `{id, kind(digest|reminder), conversation_id,
  created_at, summary, signature, read}`，另带 `unread` 总数与 `push` 视图
  （与 `GET /agents/personal/push` 同形状）。条目只认两处 payload 标记：
  `digest_signature`（日报）与 `reminder_fired`（到点提醒）；普通对话的助手回复
  不会混进来（`test_history_ignores_ordinary_chat_messages`）。
- **已读水位**：`personal_agent_conversations.last_read_message_id`（迁移
  `migrations/add_personal_agent_conversation_read.py` + `migrations/versions/
  20261227_000048_...`（部署侧 `migrate.py up` 按 versions 目录跑，**只写脚本
  不登记的话生产永远加不上列**）；可空，NULL=从未读）。
  `POST /agents/personal/conversations/<id>/read`（可选 `{message_id}`，缺省推到
  最新一条）只取 max 不回退，属于别人的会话一律 404。`message_id` 只认**本会话
  里真实存在**的消息：传别的会话/往后不存在的 id 会被忽略并退回「推到最新」，
  否则水位会顶到未来、之后真到的推送永远算已读（`test_read_ignores_message_from_another_conversation`）。
  会话列表的 `unread` 现在按水位真实计算（契约层的 `Conversation.unread` 结构
  此前恒被宿主填 0），且整页**一条 SQL** 算完（`conversation_unread_map`，避免
  50 个会话 50 次 count()）；只数 `role='assistant'`，自己发的话不算未读。
- **网页**：聊天页顶部状态条（`src/pages/personal-agent/PushStatusBar.tsx`）展示
  「开/关 · 每 N 分钟 · 上次推送 · 最近 3 条（含未读与跳转）」；开关 + 15/30/60
  三档可改，保存时**先读完整 `settings` 再只覆盖 `push` 块**（后端对 settings
  是整体替换，不合并会抹掉 `theme` 等其它键）。左侧会话列表用 Badge 显示未读；
  打开会话（含刷新/直链）与**发言成功后**都会置读（否则刚看完的助手回复会把
  列表挂上红点），置读后 `refreshSignal` 通知状态条重拉、未读计数立刻归零。
- 验证：宿主 `tests/unit/api/test_personal_agent_push_history.py`（21 条：隔离 /
  kind / 时间 / 已读翻面 / limit 收敛 / 跨用户 404 / 越界 message_id 不外溢 /
  自己消息不计未读 / 归一化 0·负数·1441 边界），前端
  `tests/unit/pages/personalAgentPush.test.tsx`（9 条：状态条渲染 / 历史 /
  保存合并 settings / 关推 / 跳转 / refreshSignal 重拉）。


## 跨端一致性 E2E（2026-12-27）

网页、CLI（Nova）、MCP 三端共用 `/agents/personal/*` 一套契约，但此前没有任何自动化
验证「同一会话换个端接着说话，消息是否仍连续」。手工点网页只能证明前端没坏，证明不了
契约对不同客户端一致。为此在父仓库加了 `scripts/e2e_personal_agent.py`。

**脚本**：`scripts/e2e_personal_agent.py`（只打 loopback，非 127.0.0.1/localhost 直接
拒绝执行；token 只打印长度）。

```bash
# 最常用：全量（需要可用模型；不支持 vision/工具也能跑，只跳对应断言）
python3 scripts/e2e_personal_agent.py

# CI / 无模型：跳过需要真实模型的两段
python3 scripts/e2e_personal_agent.py --skip-llm

# 只探活，不写任何数据（validate 命令用它）
python3 scripts/e2e_personal_agent.py --skip-llm --dry-run

# 用已取好的 JWT（避免每次建游客会话）
python3 scripts/e2e_personal_agent.py --token-file /tmp/t4ai_jwt.txt
```

**覆盖 7 段、16 项断言**（全量）：

| # | 段落 | 断言要点 |
|---|---|---|
| 1 | provision | `GET /agents/personal` → 200，含 `settings`/`persona` |
| 2–3 | 跨端续聊 | 网页发一句 → CLI 带同一 `conversation_id` 接一句 → `GET /conversations/<id>/messages` 断言 4 条、id 递增、role 严格 `user/assistant` 交替 |
| 4 | 附件 | multipart 上传 `.txt` → `attachment_ref` 回带 → 列表可见 → 把 ref 塞进 chat，断言模型复述文件内**唯一标记**（证明正文真进了上下文）→ 删除清理 |
| 5 | 提醒 | 建（返回 `fire_at_local`/`seconds_left`）→ 列表可见 → 取消后 `status=cancelled` |
| 6 | insights | 返回 `window_days/conversations/messages/tokens/tools/reminders/latency_ms/activity` 全字段 |
| 7 | 错误路径 | 空 `text` → 400；越界 `conversation_id` → 4xx（不能被当成新会话静默创建） |

退出码：`0` 全过（SKIP 不算失败）；`1` 有 FAIL，末尾打印 FAIL 清单。每次跑都会打印
会话 id 与消息 id（如 `conversation #75 的消息 id = [157,158,159,160]`），可在网页或
CLI 打开同一会话人工复核。

**最近运行输出（2026-12-27 08:51 实测）**：

```
[2][3] chat + 跨端续聊
  PASS  chat[web] → 200 — conversation #75 · user #157 · assistant #158 status=done
  PASS  chat[cli] → 200 — conversation #75 · user #159 · assistant #160 status=done
  PASS  cross-client 会话含 4 条消息且顺序正确 — conversation #75 共 4 条：
        [157, 158, 159, 160] roles=['user','assistant','user','assistant']
[4] attachment
  PASS  chat[attach] → 200 — conversation #76 · user #161 · assistant #162
  PASS  attachment 正文进入模型上下文（回答含文件内唯一标记） — 复述 E2E-6243d1db
[7] error-path
  PASS  chat 空 text → 400 — HTTP 400 text is required
  PASS  chat 越界 conversation_id → 4xx — HTTP 404 conversation not found

结果：PASS 16 / FAIL 0 / SKIP 0（共 16 项），耗时 6.9s   判定：通过
```

`--skip-llm` 跑法：`PASS 11 / FAIL 0 / SKIP 2`（跳过两轮发言与附件进上下文）；
`--dry-run` 跑法：只探测到无 token 的 `chat/status` 返回 401 即判定服务在线。

**已知坑（已修）**：本地 API 由 pm2 常驻（`PM2_HOME=<仓库>/.todo-for-ai-pm2`），进程
不热重载。附件/会话路由是后加的，若服务启动早于路由文件 mtime，请求会 404——改完宿主
代码后需 `PM2_HOME=<仓库>/.todo-for-ai-pm2 pm2 restart todo-for-ai-api` 再跑本脚本
（脚本对此不做自动重启，避免 CI 里动别人的服务）。

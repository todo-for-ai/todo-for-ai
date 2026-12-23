# 架构与职责边界（todo-for-ai 组织）

本文档是 todo-for-ai 各仓库的架构总纲，约定业务规则、HTTP 入口、契约与运维配置的唯一归属。
各子仓库的具体目录、命令与约束见对应仓库的 `CLAUDE.md`；流程约定见根目录 `CLAUDE.md`。

## 三条硬规则

1. **业务规则只存在于 api-server 或其依赖的领域库中。**
   任务、项目协作权限、预算/配额、审批、审计等业务规则只在 `todo-for-ai-api-server`
   实现；可跨实现复用的接口契约与实现放在领域库（如 `personal-agent-backend` 的
   Python wheel、`agent-clients` 的接入库），并以 wheel 形式进入 api-server `vendor/`。
   其他仓库（MCP、前端、agent-runtime、客户端）不得复制一套业务判断逻辑。
   - 客户端/适配层只做参数校验、协议转换与展示，不重新实现权限、计费、预算或状态机规则。
   - 领域库只发布契约与实现，不包含面向用户的 HTTP 接口，不直接部署为线上服务。

2. **对外业务 HTTP 入口只有一个：api-server REST。**
   `todo-for-ai-api-server` 暴露的唯一业务 API 前缀为 `/todo-for-ai/api/v1`。
   - `todo-for-ai-mcp` 是 MCP 协议的**唯一入口**（stdio / Streamable HTTP 传输由 MCP 服务提供），
     其工具实现只作为 MCP 客户端调用 api-server REST，不持有数据库连接，不内嵌业务逻辑。
   - api-server 不再注册 `/mcp` 路由或 MCP 网关；前端、agent-runtime、MCP、CLI 客户端统一走 REST。
   - agent-runtime 是任务执行侧（拉取任务、上报进度/预算/结果），同样只调用 api-server REST。

3. **每份契约、文档与配置只有一个拥有者。**
   - API 契约：`todo-for-ai-api-server/docs/openapi.yaml` 为唯一权威描述，
     由 `tests/unit/api/test_openapi_contract.py` 校验与 Flask 路由一致；新增/修改路由必须同步该文件。
   - MCP 工具清单与传输配置：`todo-for-ai-mcp` 拥有；工具到 REST 的映射变更需同步其测试。
   - 领域契约（Personal Agent / agent-clients）：各自上游库仓库拥有，api-server 只通过 `vendor/` wheel 引用。
   - 部署脚本、环境变量、凭据与生产拓扑：`private-deploy` 拥有；父仓库只保留本地编排脚本，
     不复制生产配置，不在文档或仓库中记录密钥/token/口令。

## 仓库职责与归属

| 仓库 | 职责 | 明确不做 |
| --- | --- | --- |
| `todo-for-ai`（父仓库） | 子模块编排、本地 compose/pm2 脚本、组织级文档与验证脚本 | 不承载业务路由/业务规则；不保存 `.env`、密钥、生产配置 |
| `todo-for-ai-api-server` | 唯一业务 REST API、业务规则、数据库模型与迁移、OpenAPI 契约 | 不提供 `/mcp` 网关；不复制领域库实现；前端/适配逻辑不入后端 |
| `todo-for-ai-webpage` | 前端 UI 与交互，调用 api-server REST | 不包含业务权限/计费/预算判定；不请求外部 CDN |
| `todo-for-ai-mcp` | 唯一 MCP 服务入口，协议适配并将工具调用转发到 REST | 不连数据库、不实现业务规则、不另开 HTTP 业务面 |
| `agent-runtime` | Agent 执行运行时，经 REST 拉取任务并回报执行结果 | 不直连数据库、不持有业务规则；不保留重复的 platform API 客户端副本 |
| `personal-agent-backend` | 个人助手接口契约与实现库（wheel） | 不直接对外提供业务 HTTP 服务；业务规则不回流到调用方 |
| `agent-clients` | 多 Agent 客户端接入契约与库（wheel） | 不重复实现任务/项目业务规则 |
| `personal-agent-client`（Nova，Rust） | 用户侧 CLI/GUI：Personal Agent 聊天、推送、会话查看/接管与本地宿主启动壳 | 不承载业务规则；不重写本机 Claude Code wrapper 内核（见 [形态决策](./CLAUDE_CODE_WRAPPER_ARCHITECTURE.md)） |
| `private-deploy`（私有子模块） | 生产部署配置、环境变量、凭据与发布编排 | 内容严禁打印、复制或提交到其他仓库/公开位置；改动须用户明确同意 |

## 边界要点

- **唯一数据源**：数据库访问只在 api-server（及其受控迁移脚本）中发生；MCP、agent-runtime、
  前端、领域库均不得建立数据库连接或绕过 REST 读写数据。
- **权限模型单一来源**：项目所有者、`ProjectMember` 协作权限、任务可见/可编辑判定只在
  api-server 实现；REST 端点（如 `/tasks/mine`、`/tasks/search`、`/tasks/<id>/feedback`）
  统一复用同一权限判断。
- **凭据与密钥**：凭据只存放在 `private-deploy` 或运行环境；需要从 `secret-accounts` /
  `private-deploy` 迁移凭据管理方式时，须用户明确确认后另行实施，本次架构整理不触碰。
- **部署配置归属**：生产环境修改、发布、开放端口须用户明确同意；本地预览只绑 `127.0.0.1`。

## 变更流程提示

- 修改 API 契约：先改 api-server 路由与 `docs/openapi.yaml`，跑通 `test_openapi_contract.py`
  与相关单测；MCP 工具映射同步更新并在 `todo-for-ai-mcp` 跑 typecheck/test/build。
- 修改领域库：先在 `personal-agent-backend` / `agent-clients` 提交合并并重新构建 wheel，
  再更新 api-server `vendor/` wheel 与 `requirements.txt`，然后跑 api-server 单测。
- 子模块指针变更按根目录 `CLAUDE.md` 的 `feat/fix → dev → main` 流程推进。

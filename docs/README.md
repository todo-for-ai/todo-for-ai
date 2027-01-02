# docs 索引

> 约定：`docs/` 根只放本索引；新文档按类别落 `docs/<类别>/YYYY-MM-DD-<slug>.md`，并按类别目录维护索引。
> 类别：`plans/`（方案）、`audits/`（审查/审计）、`design/`（设计）、`ops/`（部署运维）、`guides/`（使用/开发指南）、`notes/`（笔记）、`archive/`（被取代的旧文档）。

## 索引目录

- [ops/](ops/README.md) — 部署与运维记录（生产发布方式、环境、回滚）
- [guides/](guides/README.md) — 使用与开发指南（定稿后从根目录迁入）
- [plans/](plans/README.md) — 方案与计划
- [audits/](audits/README.md) — 审查与测试报告
- [design/](design/README.md) — 设计文档
- [notes/](notes/README.md) — 零散笔记

### 重点设计文档

- [design/2027-01-01-agent-auto-run.md](design/2027-01-01-agent-auto-run.md) — Agent 自动干活机制：三条既有链路、四个缺口、`auto_run_enabled` 开关语义与实施拆分
- [design/2027-01-02-auto-run-visibility.md](design/2027-01-02-auto-run-visibility.md) — 自动干活的可见性：派发阻断持久化 + `auto-run/overview` 只读接口与前端概览卡片

## 根目录存量文档（待逐步迁入上述类别）

架构与规范：`ARCHITECTURE.md`、`AGENT_PLATFORM_SPEC.md`、`API.md`、`database-design.md`、`CLAUDE_CODE_INTEGRATION_DESIGN.md`、`CLAUDE_CODE_WRAPPER_ARCHITECTURE.md`、`BUDGET_CONTROL_DESIGN.md`、`WORKFLOW_CANVAS_AND_INTEGRATIONS.md`、`A_CHAIN_SECRET_EXPANSION_V2.md`、`AGENT_DETAIL_EXPANSION_V12.md`、`DIFY_WORKFLOW_BENCHMARK.md`、`ENGINEERING_AT_SCALE.md`、`REFERENCE_BENCHMARK.md`、`PRODUCT_ROADMAP.md`。

功能与使用：`PERSONAL_AGENT.md`、`CLIENT_SESSIONS.md`、`notification-architecture.md`、`notification-system-plan.md`、`AI_CLIENT_INTEGRATION.md`、`AGENT_RUNTIME_SKILL.md`、`USER_GUIDE.md`、`FAQ.md`、`testing-guide.md`、`MCP_TEST_CASES.md`、`MCP_PRIVATE_DEPLOYMENT.md`、`PRIVATE_DEPLOYMENT.md`、`QUICK_DEPLOY.md`、`Milkdown-react-doc.md`。

子目录：`agent-runtime/`、`images/`、`Milkdown/`、`private/`、`superpowers/`。
- [design/2027-01-02-orphan-reclaim.md](design/2027-01-02-orphan-reclaim.md) — 孤儿任务回收：IN_PROGRESS 却无活跃租约的任务按宽限期回 TODO（两条路径分界与幂等）
- [design/2027-01-02-role-model-redesign.md](design/2027-01-02-role-model-redesign.md) — 组织/项目/用户/Agent 角色模型重规划：字段口径、字段权威性一览、对象版/ID 版判权调用点核对、角色阶梯映射、授权关系化（T1–T7 落地 + 第二轮 T8–T11 收敛，状态已落地）

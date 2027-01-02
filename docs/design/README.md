# design/

- [2027-01-01-agent-auto-run.md](2027-01-01-agent-auto-run.md) — Agent 自动干活机制：三条既有链路、四个缺口、`auto_run_enabled` 开关语义与实施拆分
- [2027-01-02-auto-run-visibility.md](2027-01-02-auto-run-visibility.md) — 自动干活的可见性：`dispatch.blocked` 阻断持久化（七道门 + 节流 + savepoint 隔离）与 `GET /workspaces/<wid>/auto-run/overview` 概览接口/前端卡片
- [2027-01-02-role-model-redesign.md](2027-01-02-role-model-redesign.md) — 组织/项目/用户/Agent 四类对象的归属、角色与协同逻辑重规划（七处结构性问题的现状盘点、目标模型、字段口径表 + 字段权威性一览、组织↔项目角色阶梯映射、五步迁移路径、第二轮收敛 T8–T11、对象版/ID 版判权调用点核对）
- [2027-01-02-orphan-reclaim.md](2027-01-02-orphan-reclaim.md) — 孤儿任务回收：IN_PROGRESS 却无活跃租约的任务按 1800s 宽限期回 TODO 并写 TaskHistory（两条路径分界 + 幂等双保险）

# 组织 / 项目 / 用户 / Agent 角色模型重规划

日期：2027-01-02　状态：已落地（T1–T11 全部完成；T1–T7 于 2027-01-02 发布生产，第二轮 T8–T11 于 2027-01-03 合入 dev）

本文重规划四类核心对象的**数据结构字段**与**协同逻辑**（谁能对谁做什么），只处理
「归属 / 角色 / 授权」这一层，不改业务功能。所有结论都能落到具体文件行号，落地任务在
文末「实施拆分」给出。

## 一、现状盘点：七处结构性问题

### 1.1 Agent 有「三个归属字段」，语义重叠且全部可空

`models/agent.py:40` 的 `Agent` 由两套模型合并而来（工作区运行时侧 + 协作编排侧，
迁移脚本 `migrations/unify_agent_collaboration_schema.py`），因此同时带着三层归属：

| 字段 | 行号 | 语义 | 可空 |
| --- | --- | --- | --- |
| `workspace_id` | `models/agent.py:47` | 所属工作区（组织） | 是（协作侧创建的 Agent 为空） |
| `creator_user_id` | `models/agent.py:48` | 创建者用户 | 是 |
| `owner_id` | `models/agent.py:95` | 所有者用户（协作侧） | 是 |

三者没有约束关系：一个 Agent 可以既无工作区也无 owner，也可以 workspace 属于 A 组织
而 owner 是 B 组织的用户。运行时的绝大多数查询只认 `workspace_id`
（`grep -rn "agent.workspace_id" api/ services/` 命中 118 处），而人与 Agent 的「归属
关系」判定各自又写了一遍回退表达式：

```
api/inbox_service.py:148      return agent.owner_id or agent.creator_user_id
api/client_sessions.py:90     owner_id = agent.owner_id or agent.creator_user_id
api/agents/messaging.py:113   recipient.owner_id or recipient.creator_user_id or current_user.id
api/agents/messaging.py:249   to_agent.owner_id or to_agent.creator_user_id or current_user.id
services/project_access.py:143 agent_project_access() 内 owner_id or creator_user_id（两处）
```

即 `owner_id` 优先、`creator_user_id` 兜底这套规则被复制了 5 遍，且没有一处是权威定义。

### 1.2 组织角色双轨：单枚举 + 自定义角色绑定并存

`models/organization.py` 里两套角色模型同时存在：

- 旧轨：`OrganizationMember.role`（`models/organization.py:124`），枚举
  `OrganizationRole`（`:19`）= owner/admin/member/viewer 四档；
- 新轨：`OrganizationRoleDefinition`（`:34`，组织内自定义角色，`key` 组织内唯一，
  `is_system` 标记内置）+ `OrganizationMemberRole`（`:164`，成员与角色多对多绑定），
  `OrganizationMember.role_bindings`（`:142`）为关系。

写入时靠 `api/organizations/shared.py:117 _replace_member_roles` 全量删重建绑定，再由
`:130 _sync_member_primary_role` 取「系统角色里的最高优先级」回写 `member.role`；读取时
`models/user.py:290 get_organization_roles()` 先读绑定，**绑定为空才**回退旧枚举字段，
`models/user.py:345 get_organization_role()` 再用硬编码优先级
`['owner','admin','member','viewer']` 选一个主角色。

问题在于：新建成员的地方仍直接写枚举（`api/organizations/routes_members.py:117`
`role=OrganizationRole.MEMBER`），创建组织的 owner 也直接写枚举
（`api/organizations/routes_organizations.py:214`）。也就是说「绑定表是真相、枚举是缓存」
这条规则只写在了 `_replace_member_roles` 一条路径上，旁路写点没有调用它，两人不同步时
`member.role` 与实际绑定可以互相矛盾。

### 1.3 项目五档角色 vs 组织四档角色，没有映射规则

- 项目侧 `models/project_member.py:12 ProjectMemberRole`：OWNER/ADMIN/**MAINTAINER**/
  MEMBER/VIEWER 五档，`role_rank()`（`:90`）依次 4/3/2/1/0，`can()`（`:106`）把动作分成
  view/edit/manage/admin 四级，阈值为 viewer+/member+/maintainer+/owner。
- 组织侧 `OrganizationRole`：四档，**没有 MAINTAINER**。

两侧都是「阶梯式角色」，但没有任何一处函数说清「组织 admin 在项目里等于什么」。
`services/project_access.py:195 agent_project_role()` 的现状最典型：工作区 Agent 一律
返回 `ProjectMemberRole.MEMBER`，完全忽略它真正归属的那个人的组织角色——一个挂在组织
admin 名下的 Agent，在项目里被当成普通成员。

`MAINTAINER` 全仓只在 `models/project_member.py`、`services/project_access.py:32,39,45`、
`api/project_repo/lifecycle.py:237` 出现；组织侧 grep 不到（组织没有「可管理但非管理员」
这一档）。

### 1.4 `allowed_project_ids` 是 JSON 列，不是关系表

`models/agent.py:58 allowed_project_ids = Column(JSON, comment='允许访问的项目ID列表')`。
它承载的是「授权关系」，却是 JSON：

- 无法给 `project_id` 建索引，也无法加外键，项目删了 ID 仍留在 JSON 里；
- 无法回答「这个项目被哪些 Agent 授权」，只能全表扫；
- 与 `OrganizationAgentMember`（`models/organization_agent_member.py:33`，组织与 Agent 的
  成员关系，unique(organization_id, agent_id)）并存，一个 Agent 对项目的可达性要从
  JSON + 成员表 + workspace 三处拼出来（`services/project_access.py:143 agent_project_access`）。

### 1.5 工作区级判权停留在 api 层

`docs/ARCHITECTURE.md` 的硬规则是「权限模型单一来源在 api-server」，但工作区（=组织）
一级的判定实际写在路由工具模块里：

```
api/agent_common.py:50  ensure_workspace_access()        # 只判 can_access_organization
api/agent_common.py:56  ensure_agent_manage_access()     # creator 或 workspace owner/admin
api/agent_common.py:70  ensure_workspace_manage_access() # workspace.owner_id 或角色 in {owner,admin}
```

对比：项目级判定已经收在 `services/project_access.py`（用户侧
`get_user_project_role` / `user_can_*_project`，Agent 侧 `agent_project_access`）。
同一套「谁能管这个容器」的语义，一半在 services、一半在 api 层，且
`ensure_workspace_manage_access` / `ensure_workspace_access` 分别被引用 **38 次 / 81 次**，
一旦要调整「admin 之外谁可管理」，改动点不在业务层而在 api 工具模块里。

### 1.6 Task 的归属表达是第四套

`models/task.py` 同时有 `project_id`（`:39`）、`owner_id`（`:40`，注释自承「冗余字段，
性能优化」）、`assignee_id`/`creator_id`（`:41`/`:42`）、`assignees`（JSON，`:69`）、
`creator_type`+`creator_identifier`（`:75`/`:76`，'human'/'ai' + 字符串标识）。
任务的「谁创建 / 归谁 / 指派给谁」分散在 6 个字段里，其中 `owner_id` 是为查询性能加的
冗余列，和 `project.owner_id` 不是一回事（`api/personal_agent_chat_host.py:923` 的注释就
记录了这个坑：在别人项目里建的任务 `owner_id` 不归自己）。

### 1.7 角色比较逻辑硬编码散落

`role in {'owner','admin'}`、`role in {'owner','admin','maintainer'}` 这类字面量集合在
`api/`、`services/`、`models/` 共 7 处，另有多处 `'owner'`/`'admin'` 字符串直接比较
（前端 `todo-for-ai-webpage` 侧还有 12 处 `maintainer` 字面量，`ProjectMembersTab.tsx:12`
自建了一份 `MemberRole` 联合类型）。新增一档角色或调整某档权限，需要同时改后端判定、
前端类型、以及这些散落的字面量集合。

## 二、目标模型

一句话：**归属只有一个方向（谁拥有 / 哪个容器），角色只有一个阶梯（四档 + 项目侧可选
第五档），授权只有一张关系表，判定只有 services 一个入口。**

```
用户(User) ──owner──> 组织(Organization) ──member(角色绑定)──> 用户
     │                        │
     │ owner                  │ workspace
     ▼                        ▼
项目(Project) <──grants──  Agent ── effective owner ──> 用户
     ▲                        │
     └── ProjectMember(角色) ──┘（人类成员）
```

四条目标规则：

1. **Agent 的归属用户有唯一解析**：`effective_owner = owner_id or creator_user_id`，
   由模型方法提供，全仓不再各写一遍。`workspace_id` 只表示「运行时容器」，不表示归属。
2. **组织角色的真相是 `organization_member_roles` 绑定**，`organization_members.role`
   降级为派生缓存：任何改变绑定的写点都必须经同一个函数重算，禁止裸写枚举。
3. **角色阶梯显式映射**：组织四档 owner/admin/member/viewer 与项目五档
   owner/admin/maintainer/member/viewer 之间有一张显式映射表（组织侧不引入
   MAINTAINER，MAINTAINER 是项目内部的「可管理但非管理员」档）。
4. **授权关系进关系表**：Agent 对项目的额外授权由 `agent_project_grants`
   （agent_id/project_id 唯一）承载，旧 JSON 列只读兼容、不再写入。

## 三、字段口径

| 对象 | 字段 | 口径（重规划后） |
| --- | --- | --- |
| Organization | `owner_id` | 唯一所有者；与 `OrganizationMember.role=owner` 绑定必须同时成立（创建时双写） |
| OrganizationMember | `role` | **派生缓存**，值为 `_sync_member_primary_role` 按系统角色优先级计算的结果，不接受直接写 |
| OrganizationMemberRole | (member_id, role_id) | **唯一真相**，自定义角色也走这里；`is_system=False` 的角色不参与主角色计算 |
| Project | `owner_id` | 项目所有者；`organization_id` 可空 = 个人项目（空组织项目的一切判定走 owner/成员） |
| ProjectMember | `role` | 五档阶梯，`role_rank` 4/3/2/1/0；项目 owner 即使无成员行也视为 OWNER |
| Agent | `workspace_id` | **运行时容器**，不表示归属；不得用于「谁拥有这个 Agent」 |
| Agent | `owner_id` / `creator_user_id` | 归属用户；统一经 `effective_owner_user_id()` 解析，owner 优先 |
| Agent | `allowed_project_ids` | 存量兼容字段，**只读**；新写入走 `agent_project_grants` |
| AgentProjectGrant | (agent_id, project_id) | 授权关系唯一载体，可索引、可审计、随项目/Agent 删除级联 |
| Task | `owner_id` | 冗余性能字段，语义等于「所属项目的 owner」，不作为权限依据 |

### 三之二、字段权威性一览（谁是权威、谁是派生）

上表列的是逐字段口径；本表按**三类判权问题**归并，明确每类的权威来源、派生缓存与唯一读/写入口。
凡标「唯一」处，其它文件不得再写第二份实现；新增调用方一律复用该入口。

| 判权问题 | 权威来源（唯一真相） | 派生缓存 / 只读兼容 | 唯一读入口 | 唯一写入口 |
| --- | --- | --- | --- | --- |
| 组织角色（谁能管组织） | `organization_member_roles` 绑定（`OrganizationMemberRole`，自定义角色 `is_system=False` 也走这里） | `OrganizationMember.role` 主角色缓存：仅取系统角色里按 `ROLE_PRIORITY`（`models/organization.py:29`，由 `OrganizationRole` 枚举派生；`api/organizations/constants.py:3` 只 re-export）最高的一档，由 `api/organizations/shared.py:_sync_member_primary_role` 重算 | `User.get_organization_roles` / `User.get_organization_role`（`models/user.py:290` / `:345`，绑定优先、组织 owner 直出）→ `services/role_ladder.organization_project_role_floor` 映射成项目角色下限 | 仅 `api/organizations/shared.py:_replace_member_roles`（写完绑定即调同步函数），禁止裸写 `member.role` 枚举 |
| Task 归属与访问（谁能看/改任务） | 项目级可见性：项目 owner 或 ACTIVE `ProjectMember`（viewer+ 可见、member+ 可写）；`Task.project_id` 为 `nullable=False`（`models/task.py:39`），任务**必属项目** | `Task.owner_id`（`nullable=True`，`models/task.py:40`）是冗余展示字段，**不单独构成权限依据**；仅当调用方拿不到项目对象时作为归属兜底 | `services/project_access.user_can_access_task(user, task, project=None)`（`services/project_access.py:134`，T9 收敛的单一实现）与纯 ID 变体 `user_id_can_view_project`（`:130`） | 随创建/转移任务的写点维护，判权一律只读上列入口 |
| 跨项目授权（Agent 能进哪些项目） | `agent_project_grants` 关系表（`(agent_id, project_id)` 唯一，可索引、可审计、随项目/Agent 删除级联） | `Agent.allowed_project_ids`（JSON 列）**只读兼容**：仅当关系表对该 Agent 无任何记录时回退使用 | `services/agent_project_grants.effective_agent_project_ids(agent)`（双读唯一实现）；上层包装 `services/project_access._agent_allowed_project_ids` / `models/agent.py:Agent.effective_project_ids()`；判权终点 `services/project_access.agent_project_access(agent, project)` | `services/agent_project_grants.set_agent_project_grants / add_project_grant / remove_project_grant`（只写关系表，绝不回写 JSON 列） |

三条配套约束：

1. **空集合语义**：`effective_agent_project_ids` 返回空集合表示「未配置项目限制」= 该 Agent 对其工作区可见，
   由 `agent_project_access` 解释，而不是「什么都看不到」。写端传空列表即恢复这一语义。
2. **列表口径不另开路径**：`accessible_user_agents`（Agent 列表/看板）的跨项目授权只走
   `list_project_agents` → `agent_project_access`，自身不读 `allowed_project_ids`；
   `user_editable_project_ids` 只描述**人类用户**的项目可写集（项目 owner + ACTIVE member），
   与 Agent 授权完全无关——把 Agent 可见性挂到它身上属于口径错误。
3. **读端永不回写**：任何读路径（含双读回退到 JSON 列）都不得把旧列内容写回关系表；
   存量回填只在迁移脚本 `migrations/add_agent_project_grants.py` 做一次。

### 三之三、对象版 / ID 版判权的调用点核对（T11，2027-01-03）

判权函数分成两组，**签名不同、参数位置含义不同**，混用会静默失效：

| 形态 | 函数 | 接受 | 不接受 |
| --- | --- | --- | --- |
| 对象版 | `user_can_view_project` / `user_can_edit_project` / `user_can_manage_project` / `user_can_admin_project` / `user_is_project_admin` / `user_can_access_task` | `user`：`models.User` 对象；`project`：`Project` 对象**或项目 ID**（经 `_coerce_project` 兜底） | **用户 ID**——传 `user.id` 会在 `get_user_project_role` 里先执行 `project.owner_id == user.id` 抛 `AttributeError` |
| 纯 ID 版 | `user_id_can_view_project` / `user_id_can_edit_project` / `user_id_can_manage_project` | `user_id`：整数；`project`：`Project` 对象或项目 ID | 无（内部 `db.session.get(User, int(user_id))`，`user_id is None` 直接返回 `None`） |

因此判权只有两条铁律：**手里是用户对象就走对象版，手里只有 `user.id` 就走纯 ID 版**；
项目这一侧两种形态都可以传 ID（对象版会自动 `db.session.get(Project, ...)`），不必额外包装。

核对方法：`grep -rn "user_can_view_project\|user_can_edit_project\|user_can_manage_project\|user_can_admin_project" --include=*.py api/ services/`，
逐一确认第一个实参是对象还是整数。结论（2027-01-03 全仓逐点核对）：

| 位置 | 实参 | 结论 |
| --- | --- | --- |
| `api/agents/agent_assignments.py:79` | `current_user.id` + `pid`（整数） | 曾误用对象版 → **改调 `user_id_can_edit_project`** |
| `api/agents/agent_assignments.py:133` | `user.id` + `pid` | 曾误用对象版 → **改调 `user_id_can_edit_project`** |
| `api/agents/agent_assignments.py:189` | `current_user.id` + `pid` | 曾误用对象版 → **改调 `user_id_can_view_project`** |
| `api/tasks/routes_review.py:33` | `user.id` + `pid`（`db.session.query(Project.id)` 取的整数） | 曾误用对象版 → **改调 `user_id_can_edit_project`** |
| `api/tasks/routes_batch.py:37` | 动态选取的函数对象，随后 `check(current_user, task.project)` | 正确：`current_user` 与 `task.project` 都是对象 |
| `api/tasks/routes_batch.py:186` | `get_current_user()` + `task.project` | 正确 |
| `api/tasks/routes_chat.py:20` | `get_current_user()` + `task.project` | 正确 |
| `api/tasks/routes_task_graph.py:26` | `user` + `project`（路由参数加载的 `Project`） | 正确 |
| `api/task_logs.py:37` | `current_user` + `task.project` | 正确 |
| `api/tasks/routes_attachments.py:30`、`:146` | `current_user` + `task.project` | 正确 |
| `api/tasks/routes_agent_loop.py:52`、`:136` | `user` + `db.session.get(Project, ...)` | 正确 |
| `api/projects/routes_project_overview.py:70` | `current_user` + `project` | 正确 |
| `api/agents/cross_project.py:169`、`:193` | `user` + `Project.query.get(...)`；`user` + `project` | 正确（注意 `:169` 项目侧是对象，不是 ID） |
| `api/agents/knowledge.py:160`、`api/agents/conflicts.py:79`、`:84`、`api/agents/_shared.py:233`、`api/agents/run_logs.py:45`、`api/agents/messaging.py:76`、`:196`、`api/agents/protocols.py:74`、`:176`、`:182`、`api/agents/task_shared_context.py:40` | 均为用户对象 + 项目/`task.project` 对象 | 正确 |
| `api/personal_agent_chat_host.py:1329` | `user` + `project`（宿主契约保证是 `models.User`） | 正确 |
| `api/client_sessions.py:184`、`services/project_access.py:223` | 用户 ID | 早已使用 `user_id_can_view_project` |
| `services/project_access.py:165`（`user_can_access_task`）、`:291`（`validate_project_participants` 内 `db.session.get(User, pid)`） | 用户对象 | 正确 |

`user_can_manage_project` / `user_can_admin_project` 当前**没有任何调用点**（只有定义），
为对称起见 `user_id_can_manage_project` 一并补齐，后续新调用方不必再自己解包用户对象。

**回归锁定**：`tests/unit/services/test_project_access_parity.py` 对 owner / ACTIVE 成员 / 非成员 /
已移除成员四类主体断言 `user_can_view_project(user, project) == user_id_can_view_project(user.id, project)`，
并用 `inspect.getsource` 静态断言上述四处批量筛选已不再出现「传 `user.id` / `current_user.id` 给对象版」的写法。

## 四、角色阶梯与协同逻辑

### 4.1 组织四档（不动档位，只收敛真相）

| 角色 | 含义 | 可做 |
| --- | --- | --- |
| owner | 组织所有者（唯一） | 一切；不可被降级/移除 |
| admin | 管理员 | 成员增删改、角色定义增删改、工作区批量操作、Agent 管理 |
| member | 普通成员 | 参与组织内项目；不可管理成员/角色 |
| viewer | 只读成员 | 只能查看 |

系统内置角色定义见 `api/organizations/constants.py:SYSTEM_ROLE_DEFINITIONS`，优先级
`ROLE_PRIORITY = ['owner','admin','member','viewer']`。自定义角色（`is_system=False`）
可以挂在成员身上用于展示与业务标注，但**不参与主角色计算**、不改变权限。

### 4.2 组织 → 项目映射（新增的显式规则）

| 组织角色 | 在组织内项目中的项目角色 |
| --- | --- |
| owner | OWNER |
| admin | ADMIN |
| member | MEMBER |
| viewer | VIEWER |

显式项目成员身份（`project_members` 行）优先于该映射的结果（取两者中较高档）。
`maintainer` 是项目内部档位：组织 admin 与项目 owner 天然在其之上，只有被显式授予的
成员才拿到「可管理但非管理员」的权限。

**决策记录：组织侧不引入 MAINTAINER。** 理由：组织侧的管理动作是「成员与角色定义的
增删改」，不存在「可管理但不可改成员」的中间档语义；强行对齐会让组织四档变五档，并迫使
`ROLE_PRIORITY`、`SYSTEM_ROLE_DEFINITIONS`、前端角色选择器同步改，收益低于成本。

该映射已落地为单一函数 `services/role_ladder.py`：
`ORGANIZATION_ROLE_TO_PROJECT_ROLE`（四档固定映射）+ `organization_role_to_project_role()`
（未知/自定义角色键返回 None）+ `max_project_role()`（按 `ProjectMember.role_rank`
取较高档）。因此**组织四档的映射结果集合永远不含 MAINTAINER**，maintainer 只能由
项目成员行显式授予；单测 `tests/unit/services/test_role_ladder_mapping.py`
（`test_mapping_never_emits_maintainer`、`test_explicit_project_role_wins_when_higher`）锁定
该不变式。

### 4.3 Agent 的可达性与写权限（重规划后的判定顺序）

`services/project_access.py` 保持单一入口，判定顺序固定为：

1. `agent.status == ACTIVE`，否则拒绝；
2. `agent_project_grants` 有该项目的拒绝/允许记录时以表为准；无记录回退旧
   `allowed_project_ids`（存量兼容）；
3. 项目挂组织且 Agent 同工作区 → 授权来源 `workspace`；
4. 否则取 `effective_owner_user_id()`，要求该用户对该项目有可见权限 → 授权来源 `owner`；
5. 写权限：`workspace` 来源看组织角色映射（4.2），`owner` 来源看该用户在项目里的角色是否
   在 `PROJECT_EDIT_ROLES`。

`agent_project_role()` 不再一律返回 MEMBER，而是按 4.2 的映射给出真实档位（工作区 Agent
按其归属用户的组织角色映射；归属用户无组织角色时按项目成员角色，仍无则 MEMBER）。

### 4.4 跨项目授权关系化（T6 落地）

`agents.allowed_project_ids`（JSON 列）降级为**只读兼容**，授权真相收进
`agent_project_grants`（`models/agent_project_grant.py`）：`(agent_id, project_id)` 唯一约束，
`granted_by_user_id` 记录授权人，`source` 区分 `manual`/`migration`；三个 id 列与唯一约束
都可建索引（旧列做不到）。

写入端**只写表**，且只走 `services/agent_project_grants.py` 的三个函数：

| 函数 | 语义 |
| --- | --- |
| `set_agent_project_grants(agent, ids, granted_by_user_id)` | 整体替换（增删差集 + flush），返回最终集合 |
| `add_project_grant` / `remove_project_grant` | 单条增删，已存在/不存在时返回 False（幂等） |
| `effective_agent_project_ids(agent)` | 读：表有记录用表，表空回退旧 JSON 列 |

读取端统一改为 `effective_agent_project_ids()` / `Agent.effective_project_ids()`，覆盖
`project_access._agent_allowed_project_ids`、inbox、pull 报文与派发门禁、automation 概览与
runner 作用域、workspace insights、secrets selector、runtime controller 等 12 处直读
JSON 列的调用点；写端 3 处（workspace 创建/更新、组织创建 Agent）改为调
`set_agent_project_grants` 且不再写 JSON 列。

**不变式（单测锁定）**：① 写入后关系表是唯一真相、JSON 列保持为空；② 关系表有记录时旧
JSON 列不被采纳（避免双写漂移）；③ 两处都为空 = 「无项目限制、整个组织可见」的历史语义
不变；④ 迁移脚本幂等——重复执行只打印「已存在，跳过建表 / 回填 0 条授权」。

兼容兜底：`_table_ready()` 在会话自身连接上探测表是否存在，未跑迁移的老库直接回退旧列，
读取端不会 500；探测走 `db.session.connection()` 而不是 `get_bind()`，否则在 sqlite 内存库
上另开连接会丢掉未提交事务。

## 五、迁移路径（不破坏现有调用）

分五步，每步都可独立发布、可回滚：

1. **口径统一（无 schema 变化）**：新增 `Agent.effective_owner_user_id()`，替换 5 处回退
   表达式；补单测。风险最低，先落地。
2. **组织角色收敛（无 schema 变化）**：所有写成员角色的路径改为经
   `_replace_member_roles`（含新建成员、创建组织时授 owner），`member.role` 只由
   `_sync_member_primary_role` 写；补「自定义角色不改变主角色」的单测。
3. **判定下沉**：新增 `services/workspace_access.py`（`can_access_workspace` /
   `can_manage_workspace`），`api/agent_common.py` 的 `ensure_*` 改为委托，函数名与返回
   契约不变（119 处调用点零改动）。
4. **角色阶梯显式化**：新增组织角色→项目角色映射函数并入 `services/project_access.py`，
   `agent_project_role` 按映射返回；对既有测试做回归（`test_mixed_collaboration_access`
   的 13 例是主要护栏）。
5. **授权关系化**：新增 `agent_project_grants` 表与幂等迁移 `migrations/add_agent_project_grants.py`
   把存量 JSON 搬进表；读取端双读、写入端只写表；旧列保留一版发布周期后再删。

每步的验收标准与验证命令见 `vibe-goal` 任务清单（T1–T7），T7 负责端到端回归与生产
一致性探针。

## 五之二、验证证据（T7 端到端回归，2027-01-02）

### 5.1 单元测试套件

六个套件逐文件单跑全绿（`pytest -q --no-cov`，全部 exit 0），另有四套件合跑 53 passed：

| 套件 | passed |
| --- | --- |
| `tests/unit/api/test_organizations.py` | 13 |
| `tests/unit/api/test_mixed_collaboration_access.py` | 12 |
| `tests/unit/api/test_agent_access_control.py` | 26 |
| `tests/unit/api/test_tasks_access_scope.py` | 2 |
| `tests/unit/services/test_agent_project_grants.py` | 12 |
| `tests/unit/services/test_role_ladder_mapping.py` | 19 |
| **合计** | **84** |

四套件合跑（validate 命令）53 passed；T6 的 12 例关系表测试与 T5 的 19 例映射测试
单独跑亦全绿，覆盖「写端只写表 / 读端双读回退 / 迁移幂等 / 组织→项目档位映射」。

### 5.2 生产库一致性探针

探针脚本：`todo-for-ai-api-server/scripts/probe_role_consistency.py`（只读，输出
`KEY=VALUE`，异常时 exit 1）。2027-01-02 13:58 在生产 landui-001
（`/opt/todo-for-ai/src/todo-for-ai-api-server`，库内数据）执行输出：

```text
ORG_MEMBERS_TOTAL=1
ORG_MEMBER_ROLE_MISMATCH=0
AGENT_PROJECT_GRANTS_TABLE=1
AGENTS_TOTAL=1
AGENT_JSON_NONEMPTY=0
AGENT_PROJECT_GRANTS_ROWS=0
AGENT_JSON_WITHOUT_GRANTS=0
GRANT_ORPHANS=0
ROLE_CONSISTENCY_OK=1
```

即：组织成员缓存 `role` 与 `organization_member_roles` 系统角色绑定不一致数为 **0**；
`allowed_project_ids` 非空但关系表无记录的 Agent 数为 **0**；孤儿授权（指向不存在项目）
**0**；结果 `ROLE_CONSISTENCY_OK=1`、进程 exit 0。

探针可信度已反向验证：在临时 sqlite 库里人工造「绑定 admin、缓存写 member」且
「Agent 旧 JSON 非空、grants 表为空」的数据后，输出 `ORG_MEMBER_ROLE_MISMATCH=1`、
`AGENT_JSON_WITHOUT_GRANTS=1`、`ROLE_CONSISTENCY_OK=0` 并以 exit 1 结束——不是永远打绿的摆设。

### 5.3 迁移幂等性

`migrations/add_agent_project_grants.py` 在临时 sqlite 库连续执行两次：首次
`➕ 创建 agent_project_grants 表` + `✅ 回填 0 条授权`；第二次
`⏭️ agent_project_grants 已存在，跳过建表` + `✅ 回填 0 条授权`，两次均 exit 0。
生产发布时该表已由应用启动 `create_all` 建好，迁移同样输出「已存在，跳过建表」。

### 5.4 发布时间与版本

- 后端发布：2027-01-02 13:55（landui-001），api-server `main` = `51203d8`
  （含 T6 `feat/project-grants` 与 T7 探针），迁移 `add_agent_project_grants` 执行成功，
  `todo4ai-api` 重启后健康检查通过（`HEALTH_OK`）。
- 线上验收：`https://todo.myaigchub.cn/todo-for-ai/pages/login`，公网 API `health=healthy`。

## 六、实施拆分

| 任务 | 内容 | 方法论 / 风险 |
| --- | --- | --- |
| T1 | 本文（现状盘点 + 目标模型 + 字段口径 + 角色阶梯 + 迁移路径） | light / low |
| T2 | Agent effective owner 单一入口，替换 5 处回退 | standard / medium |
| T3 | 组织角色双轨收敛，`role` 降为派生缓存 | standard / medium |
| T4 | 工作区判权下沉到 `services/workspace_access.py` | standard / medium |
| T5 | 组织↔项目角色阶梯显式映射，`agent_project_role` 修正 | standard / medium |
| T6 | `agent_project_grants` 关系表 + 幂等迁移 + 双读兼容 | strict / high |
| T7 | 六套件回归 + 生产一致性探针 + 发布 | light / medium |
| T8（本轮 T1） | 组织角色优先级单一来源：`ROLE_PRIORITY` 下沉到 `models/organization.py:29`，`api/organizations/constants.py:3` 只 re-export | standard / medium |
| T9（本轮 T2） | Task 归属与访问判定收敛：`services/project_access.user_can_access_task`（`:149`）成唯一实现，`api/inbox_service.py:459`、`api/client_sessions.py:179` 只委托 | standard / medium |
| T10（本轮 T3） | Agent 可见性口径核对：`accessible_user_agents`（`:379`）链路只走 `list_project_agents → agent_project_access → effective_agent_project_ids`，`user_editable_project_ids`（`:308`）与人无关；补 4 例端到端 + 变异测试 | standard / medium |
| T11（本轮 T4） | 对象版 / ID 版判权分流：`user_id_can_edit_project`（`:134`）与 `user_id_can_manage_project`（`:145`）补齐，4 处传用户 ID 的调用点改调纯 ID 变体，`test_project_access_parity.py` 锁定双版本一致性 | fix / medium |

## 六之二、第二轮收敛（T8–T11，2027-01-03）

第一版（T1–T7）解决的是「结构性问题」（字段重叠、双轨、JSON 列）；第二轮不再改动表结构，
只把**同类判权问题收敛到唯一入口**，逐条如下：

| 收敛项 | 之前 | 之后（唯一入口 / 证据） |
| --- | --- | --- |
| 组织角色优先级 | `api/organizations/constants.py` 一份规范副本，`models/user.py:348` 与 `api/dashboard.py:191` 各自手写 `['owner','admin','member','viewer']`，三份并存改一处漏两处 | 常量下沉到 `models/organization.py:29`（由 `OrganizationRole` 枚举派生），其余两处改为导入；`api/organizations/constants.py:3` 仅 re-export。改优先级只需动枚举，三处自动同步 |
| Task 归属与访问 | `api/inbox_service.py` 与 `api/client_sessions.py` 各自手写 `project.owner_id == user.id` + 查 `ProjectMember` | `services/project_access.user_can_access_task(user, task, project=None)`（`services/project_access.py:149`）成唯一实现，`api/inbox_service.py:462` 与 `api/client_sessions.py:186`（`_project_accessible` 走 `user_id_can_view_project`）只委托，api 层不再出现裸 owner 比较 |
| Agent 列表/看板可见性 | `accessible_user_agents` 与 `user_editable_project_ids` 口径易混（后者被误当成 Agent 授权入口） | 文档 + docstring 钉死：`accessible_user_agents`（`services/project_access.py:379`）只走 `list_project_agents → agent_can_access_project → agent_project_access → _agent_allowed_project_ids → effective_agent_project_ids`；`user_editable_project_ids`（`:308`）只由 `Project.owner_id` + `ProjectMember` 决定，与 Agent 授权无关。补 `TestVisibilityScopeEndToEnd` 4 例 + 变异测试（把 `effective_agent_project_ids` 改成 JSON 优先读序，4 例立刻 FAILED） |
| 对象版 / ID 版判权 | 对象签名函数被传 `user.id`（`api/agents/agent_assignments.py:79/:133/:189`、`api/tasks/routes_review.py:33`），抛 `AttributeError` 导致批量筛选整屏 500 | 补齐纯 ID 变体 `user_id_can_view_project`（`:130`）/ `user_id_can_edit_project`（`:134`）/ `user_id_can_manage_project`（`:145`），4 处调用点改调 ID 变体；`tests/unit/services/test_project_access_parity.py` 10 例断言 owner / ACTIVE 成员 / 非成员 / REMOVED 四类主体双版本结果一致，并静态锁住批量筛选不再把用户 ID 传给对象签名。逐点核对表见「三之三」 |

两轮的共同原则保持不变：**判权只在 `services/` 里有一套实现，api 层只调用不判断**；
权威来源与派生缓存的关系见「三之二 字段权威性一览」。

## 七、已知风险

- `ensure_workspace_access` / `ensure_workspace_manage_access` 分别被引用 81 / 38 次，
  第 3 步只做「委托」不做「重写」，任何语义变化都会波及大量端点；视为高风险改动，
  必须保持返回契约（`None` 或 Flask response）与状态码不变。
- `agent_project_role` 改变返回值（MEMBER → 真实档位）后，依赖「工作区 Agent 一律
  MEMBER」的既有测试与前端展示（`ProjectMembersTab` 的角色徽标）需要同步观察，
  以 `test_mixed_collaboration_access` 13 例为回归基线。
- 存量 JSON 授权与新表并存的双读窗口期，两个来源冲突时以表为准；迁移脚本必须有
  「第二次执行跳过」的幂等输出，避免重复发布时插重复行。
- 生产库目前只有 1 个 Agent 且 `auto_run_enabled=0`（2027-01-02 核对），存量数据量小，
  但探针仍需给出「不一致数为 0」的明确数字，而不是「看起来没问题」。

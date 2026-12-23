# 让 Claude Code / Codex / Cursor 接入 Todo for AI

> 结论先行：本项目的 MCP 服务是 **stdio-only**（标准 MCP 传输）。客户端把
> `npx @todo-for-ai/mcp` 当子进程拉起即可，**不要**给一个 URL 让它连——HTTP
> 传输代码存在但未启用。
>
> 已验证：`initialize` → `tools/list` 在 stdio 下正常返回（默认 core 25 个工具）。
>
> 会话级进度上报（hooks → `/client-sessions` → 看板）、客户端接口层与 100 会话容量评估见
> [CLIENT_SESSIONS.md](CLIENT_SESSIONS.md)。

---

## 0. 先拿一个 API Token

1. 登录平台 → 右上角头像 → **API 令牌**；
2. 创建令牌（形如 `todo4ai-...`），**复制一次**（只显示一次）；
3. 记下平台地址，例如本机自建：`http://localhost:50110/todo-for-ai/api/v1`。

> 外部 Agent 用**自己的 API Token** 调接口，权限随令牌所属用户。它能看到/操作
> 的范围就是这个用户能访问的项目与任务。

---

## 1. Claude Code

### 方式 A：命令行注册（推荐）

```bash
claude mcp add todo-for-ai \
  --env TODO_API_TOKEN=你的令牌 \
  --env TODO_API_BASE_URL=http://localhost:50110/todo-for-ai/api/v1 \
  --env TODO_MCP_TOOLSET=standard \
  -- npx -y @todo-for-ai/mcp
```

- `--env` 可重复，值按需替换；
- `TODO_MCP_TOOLSET` 控制暴露多少工具：`core`（21，任务执行闭环 + 站点联邦派活）/
  `standard`（47，加工作流与编排）/ `all`（全部 275 个）。**建议先用 standard**，
  工具面太大反而会降低模型选对工具的概率。
- 想看当前项目可见的工具：`claude mcp list`，或在会话里让 Claude 调 `list_my_tasks`。

### 方式 B：项目级 `.mcp.json`（团队共享）

在仓库根写 `.mcp.json`（**不要把令牌提交进 git**，用环境变量占位）：

```json
{
  "mcpServers": {
    "todo-for-ai": {
      "command": "npx",
      "args": ["-y", "@todo-for-ai/mcp"],
      "env": {
        "TODO_API_TOKEN": "${TODO_API_TOKEN}",
        "TODO_API_BASE_URL": "http://localhost:50110/todo-for-ai/api/v1",
        "TODO_MCP_TOOLSET": "standard"
      }
    }
  }
}
```

然后 `export TODO_API_TOKEN=你的令牌` 再启动 Claude Code（Claude Code 会展开
`${...}` 形式的变量）。

### 用起来是什么样

```
> 用 todo-for-ai 看下我有哪些待办
  → list_my_tasks

> 把「补齐放置 gate 可观测性」这个任务领下来开始做
  → search_tasks → update_task_status(in_progress) → report_progress

> 做完了，提交结果
  → submit_task_feedback / update_task_status(done)

> 这个需求我拿不准，帮我问一下人
  → request_approval
```

---

## 2. Codex

Codex 的 MCP 配置在 `~/.codex/config.toml`（或项目内 `.codex/config.toml`）：

```toml
[mcp_servers.todo-for-ai]
command = "npx"
args = ["-y", "@todo-for-ai/mcp"]

[mcp_servers.todo-for-ai.env]
TODO_API_TOKEN = "你的令牌"
TODO_API_BASE_URL = "http://localhost:50110/todo-for-ai/api/v1"
TODO_MCP_TOOLSET = "standard"
```

> 注意：不要把令牌写进会提交的仓库文件。用 shell 导出 + 省略 `env` 表也可以
> （子进程会继承环境变量）：
> ```bash
> export TODO_API_TOKEN=你的令牌
> export TODO_API_BASE_URL=http://localhost:50110/todo-for-ai/api/v1
> codex
> ```

---

## 3. Cursor / Claude Desktop（同一套 JSON）

```json
{
  "mcpServers": {
    "todo-for-ai": {
      "command": "npx",
      "args": ["-y", "@todo-for-ai/mcp"],
      "env": {
        "TODO_API_TOKEN": "你的令牌",
        "TODO_API_BASE_URL": "http://localhost:50110/todo-for-ai/api/v1",
        "TODO_MCP_TOOLSET": "standard"
      }
    }
  }
}
```

放置位置：Cursor → Settings → MCP；Claude Desktop → `claude_desktop_config.json`。

---

## 4. 让 Agent 真正"跨机器"工作

MCP 让外部 CLI Agent 能读写任务，但**任务在谁的机器上执行**由两件事决定：

1. **本机（同一个平台）**：Agent 用 MCP 领任务，产物通过 `submit_task_feedback`
   写回；要落到代码，配好 `repo` + DoD，平台会自动开 PR。
2. **跨实例（另一个平台/另一台机器）**：在平台里配对站点（站点联邦），把任务
   `dispatch_federation_delegation` 发给对端，对端自己的 Agent 执行并把结果签名
   回传。对端不需要能访问你的内网。

```bash
# 在 Claude Code 里让 Agent 走跨站协作
> 把「导出季度报表」这个任务派给合作方站点
  → list_federation_peers → dispatch_federation_delegation(peer_id, title, ...)
> 看下进度
  → list_federation_delegations   # 带 progress_percent / progress_note
```

---

## 5. 常见问题

| 现象 | 原因 | 处理 |
|---|---|---|
| `invalid token` / 401 | 令牌过期或复制不完整 | 重新生成令牌 |
| 工具列表为空或很少 | `TODO_MCP_TOOLSET=core` | 改成 `standard` 或 `all` |
| 连不上平台 | `TODO_API_BASE_URL` 少了 `/todo-for-ai/api/v1` | 用完整路径，含末尾 API 段 |
| 工具调用报「未在当前工具集中启用」 | 工具被工具集裁剪 | 按提示设 `TODO_MCP_TOOLSET=all` |
| 客户端按 URL 连 MCP | 本项目是 stdio-only | 用 `command`+`args` 方式拉起子进程 |
| 私有部署 + 自签证书 | 证书不被信任 | 用受信任证书，或把 CA 装进系统信任链（不要关闭校验） |

---

## 6. 先跑 `whoami`：一次看清「连没连上、我是谁」

接入后第一步让模型调用 `whoami`（在 core 工具集里，默认就有）：

```
> 调用 whoami
连接正常：当前登录 guest · 角色 user
本站点：Todo4AI（site_xxx） · site_url 未配置（对端无法回调）
工具集：TODO_MCP_TOOLSET=core|standard|all（默认 core）
```

它能同时暴露三类问题：令牌无效（会直接报 401 而不是返回身份）、站点地址没配
（跨站回调会失败）、工具集太小（工具列表少）。

## 7. 验证接入成功

```bash
# 1) 包能起来并且能看到工具（stdio 冒烟）
TODO_API_TOKEN=你的令牌 \
TODO_API_BASE_URL=http://localhost:50110/todo-for-ai/api/v1 \
npx -y @todo-for-ai/mcp --version

# 2) 在客户端里：让模型调用 list_my_tasks，应返回你的任务列表
# 3) 平台侧核对：任务日志里出现 actor=AGENT 的 report_progress 记录
```

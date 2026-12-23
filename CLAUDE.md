# 仓库开发约定（Worktree + dev → main）

本仓库接下来会有**大量并发开发任务**，统一采用 **git worktree 隔离开发**，分支集成路径固定为：

```
feat/<topic> / fix/<topic>（worktree 内）
        │  merge（验证通过）
        ▼
       dev（集成分支）
        │  merge（发布/验收）
        ▼
      main（稳定分支）
```

## 1. 分支职责（禁止越级）

| 分支 | 职责 | 谁可以改 |
| --- | --- | --- |
| `main` | 稳定/发布分支，始终可构建、可部署 | **只接受来自 `dev` 的合并**；禁止直接向 `main` 提交功能改动 |
| `dev` | 集成分支，所有已完成任务的汇合点 | 只接受功能分支的合并，以及 `main` 的同步 |
| `feat/<topic>`、`fix/<topic>`、`chore/<topic>` | 单个任务/需求的开发分支 | 只在对应 worktree 内提交 |

- 新任务**必须从最新的 `dev` 切出分支**，不要从 `main` 切。
- `dev` 落后于 `main` 时先同步（`git switch dev && git merge --ff-only origin/main`），保证 `dev` 包含 `main` 全部内容。
- 紧急修复同样走 `fix/<topic>` → `dev` → `main`，不走旁路。

## 2. Worktree 位置与创建

- **Worktree 一律放在仓库内部的 `.worktrees/<topic>` 目录**（该目录已在 `.gitignore` 中忽略）。
- **禁止在仓库同级目录创建 worktree**（如 `../todo-for-ai-xxx`）；也不要在仓库外另 clone 一份副本。原因：同级目录会堆积大量同名前缀目录，无法辨认来源。
- 每个任务独占一个 worktree + 一个分支，命名保持一致：

```bash
# 1) 同步 dev
git fetch origin
git switch dev
git pull --ff-only origin dev

# 2) 创建任务 worktree（分支从 dev 切出）
git worktree add .worktrees/<topic> -b feat/<topic> dev

# 3) 进入 worktree 开发（所有编辑、构建、测试都在这里进行）
cd .worktrees/<topic>
```

- 如果使用 Claude Code 自带 worktree 功能，也只允许落在 `.worktrees/` 或 `.claude/worktrees/`（两者均已忽略），不得落到仓库外。

## 3. 开发与提交

- 主工作目录（仓库根）只用于同步 `main`/`dev`、做集成合并和最终发布；**功能代码不要直接在主目录里改**。
- 在 worktree 内完成实现、构建和测试，通过后再提交。
- 提交时**定向 `git add <具体文件>`**，禁止 `git add -A` / `git add .` / `git commit -a`，避免把无关文件、构建产物、临时文件卷进提交。
- 不要把 `.worktrees/`、`.env`、密钥、临时日志提交进仓库。
- 子模块（`todo-for-ai-api-server`、`todo-for-ai-webpage`、`todo-for-ai-mcp`、`agent-runtime` 等）在新建 worktree 后不会自动检出内容，需要时执行：
  `git submodule update --init --recursive <子模块路径>`。
  子模块改动同样在各自目录/对应分支提交，并在父仓库更新子模块指针。

## 4. 合并流程

### 4.1 功能分支 → `dev`

1. 在 worktree 内完成开发并跑通相关测试/构建。
2. 提交并推送任务分支：`git push -u origin feat/<topic>`。
3. 同步 `dev` 后合并：

```bash
git fetch origin
git switch dev
git pull --ff-only origin dev
git merge --no-ff feat/<topic>      # 保留任务边界
git push origin dev
```

4. 如果与 `dev` 有冲突，在任务 worktree 内 `git rebase origin/dev`（或合并 `origin/dev` 后解决）并重新验证，不要直接在有冲突的 `dev` 上手工改代码。
5. 合并后确认 `dev` 仍可构建/通过测试。

### 4.2 `dev` → `main`

- 当 `dev` 上的一批改动经过验证、准备发布时，由集成者在主工作目录执行：

```bash
git switch main
git pull --ff-only origin main
git merge --no-ff dev              # 或 fast-forward（团队约定：保留合并记录）
# 可选：打标签 / 触发发布
git push origin main
```

- 合并后把 `main` 再同步回 `dev`，避免 `dev` 落后：

```bash
git switch dev
git merge --ff-only origin/main
git push origin dev
```

## 5. 清理

任务合并进 `dev` 后，在仓库根目录释放 worktree 和分支：

```bash
git worktree remove .worktrees/<topic>
git branch -d feat/<topic>
git push origin --delete feat/<topic>   # 如已推送远端分支
git worktree prune                       # 清理残留元数据
```

- 任务未合并前不要删除 worktree；需要中断时保留 worktree 和分支，便于恢复。
- 定期用 `git worktree list` 检查是否有孤儿 worktree，发现后及时清理。

## 6. 并发注意事项

- 一个任务 = 一个 worktree + 一个分支，不同任务不要共用同一个 worktree。
- 多个任务同时跑服务时要**错开端口**（前端 dev server、后端 API、数据库容器等），避免端口冲突。
- 注意共享资源：本机数据库、Redis、`node_modules`、构建缓存等在不同 worktree 间可能互相影响；测试尽量使用独立库/独立端口，或在测试前确认环境。
- 共享的 `.git` 目录由 git 自身加锁，正常 `commit`/`merge` 无需额外处理；不要手动修改 `.git/` 下的文件。
- worktree 目录已被忽略，不要为了让它可提交而修改 `.gitignore` 例外。
- 任何合并操作前先 `git fetch origin`，避免基于过期的远端状态操作。

## 7. 禁止事项清单

- ❌ 在仓库同级目录或仓库外新建 worktree/clone 目录。
- ❌ 在 `main` 上直接提交功能代码（只允许 `dev` → `main` 的合并，以及仓库级文档/配置的明确发布提交）。
- ❌ 从 `main` 直接切功能分支后合并回 `main`（必须经过 `dev`）。
- ❌ 使用 `git add -A` / `git add .` / `git commit -a`。
- ❌ 把未通过验证的分支合并进 `dev` 或 `main`。

> 本文件优先级高于通用全局「只基于主分支提交」约定中与本节冲突的部分：本仓库以 **worktree → feat/fix → dev → main** 为准。
> UI 约束仍以根目录 `AGENTS.md` 为准。

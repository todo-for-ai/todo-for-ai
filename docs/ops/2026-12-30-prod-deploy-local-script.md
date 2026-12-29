# 生产发布：本地一键直发（scripts/deploy-prod.sh）

> 适用范围：开发阶段的生产环境 `todo.myaigchub.cn`（宿主 landui-001 直部，非 Docker）。
> 仓库不再使用 GitHub Actions 部署（原 `.github/workflows/deploy.yml` 已于 2026-12-30 删除，
> 它指向早已不存在的 `frontend/`、`backend/` 目录和另一台主机 `107.175.69.178`，属死配置）。

## 一句话

```bash
bash scripts/deploy-prod.sh            # 前端 + 后端全量发布
bash scripts/deploy-prod.sh --dry-run  # 只读预演：列出将删除的备份、镜像概况，不写远端
```

## 发布链路

```
父仓/子仓 main（origin/main 快照，不打包工作区未提交改动）
       │ 本机构建前端（vite build） + git archive 后端源码
       ▼
scp/rsync → landui-001
       ├─ /data/todo-for-ai/web                     （nginx 静态根，--delete 覆盖前先打包备份）
       ├─ /opt/todo-for-ai/src/todo-for-ai-api-server（systemd todo4ai-api 工作目录，保留 uploads/ 与 .env）
       ├─ /data/todo-for-ai/venv/bin/python3 scripts/run-api-migrations.py …（--migrate 时，源码覆盖后、重启前）
       └─ sudo -n systemctl restart todo4ai-api → 等 127.0.0.1:50110 健康
       ▼
公网断言：index.html 主包名 == 本次构建、线上 js md5 == 本地 md5、API health=healthy
```

## 常用参数

| 参数 | 作用 |
| --- | --- |
| `--target=frontend` / `--target=backend` | 只发一端（后端会跳过重启以外的步骤；前端改动不重启服务） |
| `--dry-run` | 读一遍生产现状并打印计划（备份保留/删除清单、镜像数），不做任何写操作 |
| `--migrate=<模块,模块>` | 发布后、重启前执行 `migrations/<模块>.py`；脚本随包调用 `scripts/run-api-migrations.py` |
| `--allow-dirty` | 允许用工作区当前内容（默认要求干净树且 HEAD == origin/main） |
| `--no-prune` | 跳过旧备份与旧镜像清理 |

环境变量（默认值见脚本头部）：`DEPLOY_HOST=landui-001`、`WEB_DIR`、`API_DIR`、`BACKUP_DIR`、`VENV`、`SERVICE=todo4ai-api`、`PUBLIC_BASE=https://todo.myaigchub.cn`。

## 磁盘保留策略

生产 `/data` 已用接近 90%，所以每轮发布后自动清理：

- `/data/todo-for-ai/backups`：`web-*.tgz`、`api-src-*.tgz` 各留**最新 1 份**；数据库转储 `todo_for_ai-db-*.sql.gz` 留最近 **3 份**（它不随每次发布会话产生、压缩比高、恢复价值大）。
- 服务器 Docker 镜像（`scripts/prune-prod-images.py`）：按 **tag 里的数字段**比新旧（`20261230-001`、`v0.6.17`），**最新一版 image ID 上的所有 tag 保留**；运行中容器实际使用的 image ID 与 `latest` 指向的 ID 永不删除；tag 全无数字版本号的仓库整体跳过（不赌）。`docker rmi` 失败（共享层/仍被引用）只记 skip，末尾 `docker image prune -f` 清悬挂层；结束校验 `docker ps` 引用的镜像全部仍在（`CHECK_OK`），丢了返回 1。
  - **不要用 `.Created` 时间戳判新旧**：实测同一批构建的镜像 `.Created` 完全相同、ID 无序，按时间排序会把旧版误当最新版（隔离自测里旧 tag 一直没被删）。
  - 隔离自测：`bash scripts/test-prune-prod-images.sh`（临时 dockerd，不开端口），11 条断言覆盖「旧版被删 / latest 与同版别名保留 / 运行中镜像保留 / 无版本号仓库整体跳过 / registry 全名与短名混写」。
- GHCR 远程包清理目前**不可用**：本机 gh 令牌缺 `read:packages` 权限（`gh api 'orgs/todo-for-ai/packages?package_type=container'` 返回 403），需要用户在 GitHub 侧授权后另行处理。

## 回滚

发布失败/上线异常时用最新备份回滚：

```bash
ssh landui-001
sudo tar xzf /data/todo-for-ai/backups/web-<最近时间戳>.tgz -C /data/todo-for-ai/ --strip-components=1
sudo tar xzf /data/todo-for-ai/backups/api-src-<最近时间戳>.tgz -C /opt/todo-for-ai/src/todo-for-ai-api-server
sudo -n systemctl restart todo4ai-api
```

## 验证清单（发完必做）

1. 脚本自身结尾已断言：主包名一致、js md5 一致、公网 `health` 为 healthy；
2. 前端真实浏览器门禁（生产 base）：
   `cd todo-for-ai-webpage && SMOKE_BASE_URL=https://todo.myaigchub.cn npm run smoke:pages`
   `cd todo-for-ai-webpage && npm run ui:audit -- --base=https://todo.myaigchub.cn`
3. 交付给用户的可点入口：登录页 `/todo-for-ai/pages/login`、个人代理 `/todo-for-ai/pages/personal-agent`、看板 `/todo-for-ai/pages/kanban`。

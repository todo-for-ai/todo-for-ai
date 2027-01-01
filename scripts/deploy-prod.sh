#!/usr/bin/env bash
# 本地直发生产（landui-001）：前端静态 + 后端源码 + 可选迁移 + 镜像/备份清理
#
# 背景：开发阶段部署频繁，弃用 GitHub Actions（.github/workflows/deploy.yml 指向早已不存在的
# frontend/backend 目录与另一台主机，属死配置）。本脚本在本机构建、scp/rsync 直发生产，
# 每次发布后只保留最新一版镜像与备份，缓解 /data 磁盘压力。
#
# 用法：
#   bash scripts/deploy-prod.sh --dry-run            # 只打印计划，不动远端
#   bash scripts/deploy-prod.sh                      # 前端 + 后端全量（默认）
#   bash scripts/deploy-prod.sh --target=frontend    # 只发前端
#   bash scripts/deploy-prod.sh --target=backend     # 只发后端
#   bash scripts/deploy-prod.sh --migrate=add_personal_agent_attachments,add_personal_agent_conversation_read
#   bash scripts/deploy-prod.sh --allow-dirty        # 允许用工作区构建（默认要求干净树且 HEAD==origin/main）
#   bash scripts/deploy-prod.sh --no-prune           # 关闭旧镜像/旧备份清理（默认开）
#
# 环境变量（都有默认值）：
#   DEPLOY_HOST=landui-001        SSH 别名或 user@host
#   WEB_DIR=/data/todo-for-ai/web
#   API_DIR=/opt/todo-for-ai/src/todo-for-ai-api-server
#   BACKUP_DIR=/data/todo-for-ai/backups
#   APP_ENV=/opt/todo-for-ai/app.env   # 生产配置（systemd EnvironmentFile，迁移前会 source）
#   VENV=/data/todo-for-ai/venv
#   SERVICE=todo4ai-api
#   PUBLIC_BASE=https://todo.myaigchub.cn
#
# 安全：不打印任何 .env / token；后端覆盖时保留 uploads/、.env、__pycache__ 除外。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WEB_REPO="$ROOT/todo-for-ai-webpage"
API_REPO="$ROOT/todo-for-ai-api-server"

HOST="${DEPLOY_HOST:-landui-001}"
WEB_DIR="${WEB_DIR:-/data/todo-for-ai/web}"
API_DIR="${API_DIR:-/opt/todo-for-ai/src/todo-for-ai-api-server}"
BACKUP_DIR="${BACKUP_DIR:-/data/todo-for-ai/backups}"
APP_ENV="${APP_ENV:-/opt/todo-for-ai/app.env}"
VENV="${VENV:-/data/todo-for-ai/venv}"
SERVICE="${SERVICE:-todo4ai-api}"
PUBLIC_BASE="${PUBLIC_BASE:-https://todo.myaigchub.cn}"

TARGET=full
DRY_RUN=0
ALLOW_DIRTY=0
PRUNE=1
MIGRATIONS=""

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=1 ;;
    --allow-dirty) ALLOW_DIRTY=1 ;;
    --no-prune) PRUNE=0 ;;
    --prune-images) PRUNE=1 ;;
    --target=frontend) TARGET=frontend ;;
    --target=backend) TARGET=backend ;;
    --target=full) TARGET=full ;;
    --migrate=*) MIGRATIONS="${arg#--migrate=}" ;;
    -h|--help)
      sed -n '2,30p' "$0" | sed 's/^# /  /'
      exit 0 ;;
    *) echo "未知参数: $arg（见 --help）" >&2; exit 2 ;;
  esac
done

log() { printf '\n\033[1;34m[deploy]\033[0m %s\n' "$*"; }
ok()  { printf '\033[1;32m  ✓\033[0m %s\n' "$*"; }
warn(){ printf '\033[1;33m  !\033[0m %s\n' "$*"; }
die() { printf '\033[1;31m  ✗ %s\033[0m\n' "$*" >&2; exit 1; }

remote() { ssh -o BatchMode=yes -o ConnectTimeout=25 "$HOST" "$@"; }

STAMP="$(date +%Y%m%d-%H%M%S)"
WORK="$(mktemp -d /tmp/tfa-deploy.XXXXXX)"
trap 'rm -rf "$WORK"' EXIT

# ---------------------------------------------------------------- 前置检查
log "前置检查：SSH 连通性 / 分支状态"
remote 'echo ok' >/dev/null 2>&1 || die "无法 ssh 到 $HOST（检查 SSH 别名或网络）"
ok "SSH $HOST 可达"

# 带迁移发布时先验证 APP_ENV 可 source：必须发生在任何远端写操作（覆盖源码）之前，
# 否则会出现「源码已覆盖、迁移失败、服务未重启」的半发布状态（2027-01-02 实测踩过）。
if [ -n "$MIGRATIONS" ] && [ "$TARGET" != "frontend" ]; then
  remote "test -r '$APP_ENV' && set -a && . '$APP_ENV' && set +a && echo APP_ENV_OK" >/dev/null 2>&1 \
    || die "迁移前置检查失败：$APP_ENV 不存在，或当前 SSH 用户不可读/不可 source"
  ok "生产配置 $APP_ENV 可读"
fi

need_repo() {
  local repo="$1" name="$2"
  git -C "$repo" rev-parse --git-dir >/dev/null 2>&1 || die "$name 仓库不存在或未检出：$repo"
  git -C "$repo" fetch -q origin
  local head dirty
  head="$(git -C "$repo" rev-parse HEAD)"
  dirty="$(git -C "$repo" status --porcelain)"
  if [ "$head" != "$(git -C "$repo" rev-parse origin/main)" ] && [ "$ALLOW_DIRTY" -eq 0 ]; then
    die "$name 的 HEAD(${head:0:8}) != origin/main($(git -C "$repo" rev-parse --short origin/main))；先把 main 合到最新，或加 --allow-dirty"
  fi
  if [ -n "$dirty" ] && [ "$ALLOW_DIRTY" -eq 0 ]; then
    die "$name 工作区不干净，拒绝发布会带进未提交改动；先提交或加 --allow-dirty"
  fi
  ok "$name 版本 ${head:0:8}（干净=$([ -z "$dirty" ] && echo yes || echo no)）"
}

case "$TARGET" in
  frontend) need_repo "$WEB_REPO" webpage ;;
  backend)  need_repo "$API_REPO" api-server ;;
  full)     need_repo "$WEB_REPO" webpage; need_repo "$API_REPO" api-server ;;
esac

# ---------------------------------------------------------------- 前端构建
WEB_DIST="/dev/null"
WEB_BUNDLE=""
if [ "$TARGET" != "backend" ]; then
  log "构建前端（origin/main 快照）"
  SNAP="$WORK/web-src"
  mkdir -p "$SNAP"
  git -C "$WEB_REPO" archive origin/main | tar -x -C "$SNAP"
  # 复用本机 node_modules，避免每次 npm ci
  ln -s "$WEB_REPO/node_modules" "$SNAP/node_modules"
  ( cd "$SNAP" && npx vite build --logLevel warn ) || die "前端构建失败"
  WEB_DIST="$SNAP/dist"
  WEB_BUNDLE="$(basename "$(find "$WEB_DIST/assets" -maxdepth 1 -name 'index-*.js' | head -1)")"
  ok "前端产物 $WEB_BUNDLE（$(du -h "$WEB_DIST/assets/$WEB_BUNDLE" | cut -f1)）"
fi

# ---------------------------------------------------------------- 后端快照
API_SNAP="$WORK/api-src"
if [ "$TARGET" != "frontend" ]; then
  log "后端快照（origin/main）"
  mkdir -p "$API_SNAP"
  git -C "$API_REPO" archive origin/main | tar -x -C "$API_SNAP"
  ok "后端快照 $(find "$API_SNAP" -type f | wc -l) 个文件"
fi

# ---------------------------------------------------------------- 计划摘要
log "发布计划"
echo "  主机      : $HOST"
echo "  目标      : $TARGET"
echo "  前端目录  : $WEB_DIR${WEB_BUNDLE:+（新包 $WEB_BUNDLE）}"
echo "  后端目录  : $API_DIR"
echo "  备份目录  : $BACKUP_DIR（发布前备份，随后只保留最新一版）"
echo "  迁移      : ${MIGRATIONS:-无}"
echo "  清理旧镜像: $([ "$PRUNE" -eq 1 ] && echo yes || echo no)"
if [ "$DRY_RUN" -eq 1 ]; then
  log "dry-run 预演：以下为只读查询，不写远端"
  remote "cd '$BACKUP_DIR' 2>/dev/null || { echo '  备份目录不存在'; exit 0; }
    echo '  当前备份(共'\$(ls -1 | wc -l)'份，占用'\$(du -sh . | cut -f1)'):'; ls -1t | head -8 | sed 's/^/    /'
    echo '  清理后保留(web 1 / api-src 1 / db 3):'
    for pat in 'web-*.tgz' 'api-src-*.tgz' 'todo_for_ai-db-*.sql.gz'; do
      keep=1; [ \"\$pat\" = 'todo_for_ai-db-*.sql.gz' ] && keep=3
      ls -1t \$pat 2>/dev/null | head -n \$keep | sed 's/^/    KEEP /'
      ls -1t \$pat 2>/dev/null | tail -n +\$((keep+1)) | sed 's/^/    DEL  /'
    done
    echo '  镜像概况:'; docker images -q | wc -l | sed 's/^/    镜像数 /'
    docker ps --format '{{.Image}}' | sort -u | wc -l | sed 's/^/    运行中容器引用镜像数 /'"
  log "dry-run：未执行任何远端写操作"
  exit 0
fi

# ---------------------------------------------------------------- 前端发布
if [ "$TARGET" != "backend" ]; then
  log "前端：备份旧版本并覆盖 $WEB_DIR"
  tar czf "$WORK/web.tgz" -C "$WEB_DIST" .
  scp -q -o BatchMode=yes -o ConnectTimeout=25 "$WORK/web.tgz" "$HOST:/tmp/tfa-web-$STAMP.tgz"
  remote "set -e
    tar czf '$BACKUP_DIR/web-$STAMP.tgz' -C '$(dirname "$WEB_DIR")' '$(basename "$WEB_DIR")'
    mkdir -p /tmp/tfa-web-new && rm -rf /tmp/tfa-web-new/*
    tar xzf /tmp/tfa-web-$STAMP.tgz -C /tmp/tfa-web-new
    rsync -a --delete /tmp/tfa-web-new/ '$WEB_DIR'/
    rm -rf /tmp/tfa-web-new /tmp/tfa-web-$STAMP.tgz
    grep -q '$WEB_BUNDLE' '$WEB_DIR/index.html' && echo BUNDLE_OK"
  ok "前端已覆盖，index.html 引用 $WEB_BUNDLE"
fi

# ---------------------------------------------------------------- 后端发布
if [ "$TARGET" != "frontend" ]; then
  log "后端：备份并覆盖 $API_DIR（保留 uploads/.env）"
  tar czf "$WORK/api-src.tgz" -C "$API_SNAP" .
  scp -q -o BatchMode=yes -o ConnectTimeout=25 "$WORK/api-src.tgz" "$HOST:/tmp/tfa-api-$STAMP.tgz"
  remote "set -e
    tar czf '$BACKUP_DIR/api-src-$STAMP.tgz' -C '$API_DIR' .
    mkdir -p /tmp/tfa-api-new && rm -rf /tmp/tfa-api-new/*
    tar xzf /tmp/tfa-api-$STAMP.tgz -C /tmp/tfa-api-new
    rsync -a --delete \
      --exclude uploads/ --exclude .env --exclude '__pycache__/' --exclude '*.pyc' \
      /tmp/tfa-api-new/ '$API_DIR'/
    find '$API_DIR' -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
    cd '$API_DIR' && '$VENV'/bin/python3 -m compileall -q api models services migrations
    rm -rf /tmp/tfa-api-new /tmp/tfa-api-$STAMP.tgz"
  ok "后端源码已覆盖并通过 compileall"
fi

# ---------------------------------------------------------------- 可选迁移
# 顺序：前置检查 $APP_ENV → 后端源码覆盖 → 跑迁移 → 重启，保证新代码启动前表结构就位。
# 迁移器 scripts/run-api-migrations.py 是本脚本的配套文件，临时传到服务器 /tmp，用完即删。
if [ -n "$MIGRATIONS" ]; then
  [ "$TARGET" = "frontend" ] && die "--migrate 需要同时发布后端，请用 --target=backend 或全量"
  log "执行迁移：$MIGRATIONS"
  scp -q -o BatchMode=yes -o ConnectTimeout=25 \
    "$ROOT/scripts/run-api-migrations.py" "$HOST:/tmp/tfa-run-migrations.py"
  IFS=',' read -ra MIG <<< "$MIGRATIONS"
  # 生产配置全在 $APP_ENV（systemd EnvironmentFile）：显式 source 后再跑迁移器。不 source
  # 时 app.py 会退回默认的 root@localhost，MySQL 直接 1045 拒绝（2027-01-02 实测）。
  # 注意不要用 "$API_DIR/../app.env" 这种相对推导：API_DIR 在 /opt/todo-for-ai/src/ 下，
  # 上一级是 src/ 而非 /opt/todo-for-ai/，会指向不存在的文件。
  remote "set -a && . '$APP_ENV' && set +a \
    && cd '$API_DIR' && '$VENV'/bin/python3 /tmp/tfa-run-migrations.py ${MIG[*]}" \
    || die "迁移失败：$MIGRATIONS（服务尚未重启，旧进程仍在跑；修复后重跑本脚本）"
  remote "rm -f /tmp/tfa-run-migrations.py" || true
  ok "迁移完成：$MIGRATIONS"
fi

# ---------------------------------------------------------------- 重启与健康
if [ "$TARGET" != "frontend" ]; then
  log "重启服务并等待健康"
  remote "sudo -n systemctl restart '$SERVICE'
    for i in \$(seq 1 30); do
      if curl -fsS http://127.0.0.1:50110/todo-for-ai/api/v1/health >/dev/null 2>&1; then echo HEALTH_OK; exit 0; fi
      sleep 1
    done
    echo HEALTH_FAIL; exit 1" || die "后端重启后健康检查失败，日志见 /data/todo-for-ai/logs/api.err.log"
  ok "服务 $SERVICE 已重启并通过健康检查"
fi

# ---------------------------------------------------------------- 清理：备份只留最新一版
# 数据库转储不随每次发布产生，压缩比高、恢复价值大，保持 3 份；web / api-src 各留最新 1 份。
if [ "$PRUNE" -eq 1 ]; then
  log "清理备份（web/api-src 各留最新 1 份，DB 转储留最近 3 份）"
  remote "set -e
    cd '$BACKUP_DIR'
    ls -1t web-*.tgz 2>/dev/null | tail -n +2 | xargs -r rm -f
    ls -1t api-src-*.tgz 2>/dev/null | tail -n +2 | xargs -r rm -f
    ls -1t todo_for_ai-db-*.sql.gz 2>/dev/null | tail -n +4 | xargs -r rm -f
    echo '--- 清理后剩余的备份:'; ls -1t"
fi

# ---------------------------------------------------------------- 清理：未使用旧镜像
# 判定在 scripts/prune-prod-images.py 里（已由 scripts/test-prune-prod-images.sh 在隔离 dockerd 上验证）：
# 每个 repository 只留最新一版 ID / 运行中容器用到的 ID / latest 指向的 ID 的所有 tag，其余旧版本 tag 删除；
# 运行中容器引用、latest 别名、其他项目的 tag 一律不动。
if [ "$PRUNE" -eq 1 ]; then
  log "清理生产旧镜像（每个 repository 只保留最新一版，运行中容器与 latest 引用不动）"
  scp -q -o BatchMode=yes -o ConnectTimeout=25 \
    "$ROOT/scripts/prune-prod-images.py" "$HOST:/tmp/tfa-prune-images.py"
  # 清理脚本发现运行中容器引用丢失会返回 1，这里必须看退出码而不是只看输出
  remote 'python3 /tmp/tfa-prune-images.py --apply; rc=$?; rm -f /tmp/tfa-prune-images.py; exit $rc' \
    || die "镜像清理脚本失败（运行中容器引用的镜像可能已丢失，见上方输出）"
  ok "镜像清理执行完毕（明细见上）"
fi

# ---------------------------------------------------------------- 线上验收
log "线上验收（公网）"
PAGES_HTML="$(curl -fsS -m 25 "$PUBLIC_BASE/todo-for-ai/pages")" || die "公网首页抓取失败"
LIVE_BUNDLE="$(printf '%s' "$PAGES_HTML" | grep -oE 'assets/index-[A-Za-z0-9_-]+\.js' | head -1 | cut -d/ -f2)"
ok "线上 index.html 引用 $LIVE_BUNDLE"

if [ "$TARGET" != "backend" ] && [ -n "$WEB_BUNDLE" ]; then
  [ "$LIVE_BUNDLE" = "$WEB_BUNDLE" ] || die "线上主包($LIVE_BUNDLE) != 本次构建($WEB_BUNDLE)，发布未生效"
  LIVE_MD5="$(curl -fsS -m 60 "$PUBLIC_BASE/assets/$LIVE_BUNDLE" | md5sum | cut -d' ' -f1)"
  LOCAL_MD5="$(md5sum "$WEB_DIST/assets/$LIVE_BUNDLE" | cut -d' ' -f1)"
  [ "$LIVE_MD5" = "$LOCAL_MD5" ] || die "线上 js md5($LIVE_MD5) != 本地($LOCAL_MD5)"
  ok "线上 js md5 与本地构建一致：$LIVE_MD5"
fi

# 后端返回的是格式化 JSON（`"status": "healthy"` 带空格），不能按紧凑写法 grep
HEALTH_JSON="$(curl -fsS -m 20 "$PUBLIC_BASE/todo-for-ai/api/v1/health")" || die "公网健康接口请求失败"
printf '%s' "$HEALTH_JSON" | grep -q '"status": *"healthy"' || die "公网健康接口不健康：$HEALTH_JSON"
ok "公网 API health=healthy"

log "发布完成"
echo "  登录页   : $PUBLIC_BASE/todo-for-ai/pages/login"
echo "  个人代理 : $PUBLIC_BASE/todo-for-ai/pages/personal-agent"
echo "  看板     : $PUBLIC_BASE/todo-for-ai/pages/kanban"
echo "  备份     : $BACKUP_DIR/web-$STAMP.tgz / api-src-$STAMP.tgz"

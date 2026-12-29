#!/usr/bin/env bash
# 镜像清理的隔离自测：在临时 docker 数据目录里起 docker daemon（只监听 unix socket），
# 造出「最新一版 + 旧一版 + 运行中容器」三种场景，验证 prune-prod-images.py 只删旧版、
# 不动 latest 与其他别名、运行中的镜像仍在。全程不碰本机 2375/2376、不对外开端口。

set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SANDBOX="$(mktemp -d /tmp/tfa-prune-sandbox.XXXXXX)"
SOCK="$SANDBOX/docker.sock"
DATA="$SANDBOX/data"
PIDFILE="$SANDBOX/daemon.pid"

cleanup() {
  if [ -f "$PIDFILE" ]; then
    kill "$(cat "$PIDFILE")" 2>/dev/null || true
    sleep 1
    kill -9 "$(cat "$PIDFILE")" 2>/dev/null || true
  fi
  sudo -n rm -rf "$SANDBOX" 2>/dev/null || rm -rf "$SANDBOX" 2>/dev/null || true
}
trap cleanup EXIT

mkdir -p "$DATA"
sudo -n chown -R "$(id -u):$(id -g)" "$SANDBOX"
chmod 755 "$SANDBOX"

export DOCKER_HOST="unix://$SOCK"
HOST_DOCKER="unix:///var/run/docker.sock"  # 导出基础镜像到沙箱时必须用宿主 daemon

start_daemon() {
  # 用独立配置文件，避开宿主 /etc/docker/daemon.json 的 log-driver 冲突
  printf '{"log-driver":"none"}' >"$SANDBOX/daemon.json"
  sudo -n dockerd --host "unix://$SOCK" --data-root "$DATA" \
    --pidfile "$PIDFILE" --config-file "$SANDBOX/daemon.json" \
    --bridge none --iptables=false \
    >"$SANDBOX/daemon.log" 2>&1 &
  for _ in $(seq 1 40); do
    docker version >/dev/null 2>&1 && return 0
    sleep 0.5
  done
  echo "dockerd 启动失败，日志尾部："
  tail -20 "$SANDBOX/daemon.log"
  return 1
}

sudo -n true || { echo "需要 sudo -n 权限起临时 dockerd，跳过（可用 DOCKER_HOST 指向已有 daemon 手工验证）"; exit 0; }
start_daemon || exit 1
echo "临时 daemon 就绪：$DOCKER_HOST"

# ---- 同仓库最新版 + 旧版（同 tag 关系、不同内容）
printf 'FROM alpine:latest\nLABEL demo=v1\n' >"$SANDBOX/Dockerfile.v1"
printf 'FROM alpine:latest\nLABEL demo=v2\n' >"$SANDBOX/Dockerfile.v2"

docker -H "$HOST_DOCKER" save alpine:latest -o "$SANDBOX/base.tar" 2>/dev/null || sudo -n chmod 644 "$SANDBOX/base.tar"
docker -H "$HOST_DOCKER" save alpine:latest -o "$SANDBOX/base.tar"
docker load -i "$SANDBOX/base.tar" >/dev/null
docker build -q -t demo/app:v1 -f "$SANDBOX/Dockerfile.v1" "$SANDBOX" >/dev/null
docker build -q -t demo/app:v2 -f "$SANDBOX/Dockerfile.v2" "$SANDBOX" >/dev/null
docker tag demo/app:v2 demo/app:latest
docker tag demo/app:v2 demo/app:20261230-001
# 另一个仓库旧版挂着 latest（模拟 inter 项目默认拉取引用），新版只有构建号
docker build -q -t demo/legacy:v1 -f "$SANDBOX/Dockerfile.v1" "$SANDBOX" >/dev/null
docker tag demo/legacy:v1 demo/legacy:latest
docker build -q -t demo/legacy:v2-20261230 -f "$SANDBOX/Dockerfile.v2" "$SANDBOX" >/dev/null
# 仓库里全部 tag 都没有数字版本号（无 latest 也无从判定新旧，必须整体跳过，一个新 tag 都不能删）
docker build -q -t demo/wordless:blue -f "$SANDBOX/Dockerfile.v1" "$SANDBOX" >/dev/null
docker build -q -t demo/wordless:green -f "$SANDBOX/Dockerfile.v2" "$SANDBOX" >/dev/null
# registry 全名 + 短名混用（同一个仓库的两种写法，必须当成一组比较版本）
docker tag demo/app:v1 ghcr.example.org/acme/app:v1
docker tag demo/app:v2 ghcr.example.org/acme/app:v2
# 运行中容器引用唯一的镜像（沙箱里没有 alpine，用构建好的 v2 做源）
docker tag demo/legacy:v2-20261230 demo/runner:latest
CID="$(docker run -d --network none demo/runner:latest sleep 300)"

echo "造场景完成：demo/app 有 v1(旧) + v2/latest/构建号(新，同 ID)；demo/runner 有容器 $CID"
docker images --format '{{.Repository}}:{{.Tag}} {{.ID}}'

echo
echo "=== dry 计划"
python3 "$ROOT/scripts/prune-prod-images.py" | sed 's/^/  /'

echo
echo "=== 实际执行"
python3 "$ROOT/scripts/prune-prod-images.py" --apply | sed 's/^/  /'

echo
echo "=== 断言"
docker image inspect demo/app:v1 >/dev/null 2>&1 && echo "FAIL demo/app:v1 仍存在（旧版没被删）" || echo "OK 旧版 demo/app:v1 已删除"
docker image inspect demo/app:latest >/dev/null 2>&1 && echo "OK 最新版 demo/app:latest 仍在" || echo "FAIL 最新版被误删"
docker image inspect demo/app:v2 >/dev/null 2>&1 && echo "OK 同版别名 demo/app:v2 仍在" || echo "FAIL 同版别名被误删"
docker image inspect demo/runner:latest >/dev/null 2>&1 && echo "OK 运行中容器的镜像 demo/runner:latest 仍在" || echo "FAIL 运行中镜像被误删"
docker image inspect demo/legacy:latest >/dev/null 2>&1 && echo "OK 旧版上的 latest 别名被保留（不打破默认拉取）" || echo "FAIL 旧版 latest 被误删"
docker image inspect demo/legacy:v1 >/dev/null 2>&1 && echo "OK latest 指向的旧版 ID 被整体保留" || echo "FAIL latest 指向的旧版被删"
docker image inspect demo/app:20261230-001 >/dev/null 2>&1 && echo "OK 最新版的构建号别名 demo/app:20261230-001 仍在" || echo "FAIL 最新版构建号别名被误删"
docker image inspect ghcr.example.org/acme/app:v1 >/dev/null 2>&1 && echo "FAIL registry 全名的旧版没删" || echo "OK registry 全名+短名混写时旧版被删"
docker image inspect ghcr.example.org/acme/app:v2 >/dev/null 2>&1 && echo "OK registry 全名的当前版仍在" || echo "FAIL registry 全名的当前版被误删"
docker image inspect demo/wordless:blue >/dev/null 2>&1 && docker image inspect demo/wordless:green >/dev/null 2>&1 && echo "OK 无版本号 tag 的仓库被整体跳过" || echo "FAIL 无版本号仓库被误删"
docker inspect -f '{{.State.Running}}' "$CID" | grep -qx true && echo "OK 容器仍在运行" || echo "FAIL 容器被杀"

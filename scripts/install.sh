#!/usr/bin/env bash
# 衡枢 HENGSHU 一键安装（Linux x86_64 / aarch64）
#
# 一键安装（GitHub 拉取）：
#   curl -fsSL https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.sh | bash
#
# 选项：
#   --dir PATH              安装目录（默认 ~/hengshu；数据/配置/镜像库都在里面）
#   --arch x86_64|aarch64   强制架构（默认自动探测）
#   --with-image-server     同时拉取图像服务镜像 tar（大，约 13GB，跑图像生成才需要）
#   --image-server-only     只补拉图像服务 tar 进镜像库（已装过平台时用）
#
# 设计理念：安装零提问——密钥/密码全部自动生成并打印；License、语义引擎、
# 规则、租户、模型库等全部在安装完成后打开网页自行配置（见系统设置页）。
set -euo pipefail

VERSION="${HS_VERSION:-v1.3.0}"
REPO="Richardszwz/hengshu-platfrom"
BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
DIR="${HS_DIR:-$HOME/hengshu}"
ARCH=""
WITH_IMAGE=0
IMG_ONLY=0
# redis 镜像默认走 daocloud 镜像站（docker.io 常被墙）；可用 REDIS_IMAGE 覆盖
REDIS_IMAGE="${REDIS_IMAGE:-docker.m.daocloud.io/library/redis:7}"

log()  { printf '\033[36m==>\033[0m %s\n' "$*"; }
warn() { printf '\033[33m[!]\033[0m %s\n' "$*"; }
die()  { printf '\033[31m[×]\033[0m %s\n' "$*" >&2; exit 1; }

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR="$2"; shift 2 ;;
    --arch) ARCH="$2"; shift 2 ;;
    --with-image-server) WITH_IMAGE=1; shift ;;
    --image-server-only) IMG_ONLY=1; shift ;;
    -h|--help) sed -n '2,14p' "$0"; exit 0 ;;
    *) die "未知参数: $1（--help 看用法）" ;;
  esac
done

# ---------- 架构探测 ----------
if [ -z "$ARCH" ]; then
  case "$(uname -m)" in
    x86_64|amd64)  ARCH=x86_64 ;;
    aarch64|arm64) ARCH=aarch64 ;;
    *) die "不支持的架构: $(uname -m)（可用 --arch 手动指定）" ;;
  esac
fi
[ "$ARCH" = "x86_64" ] || [ "$ARCH" = "aarch64" ] || die "--arch 只接受 x86_64/aarch64"

# ---------- docker ----------
DOCKER=""
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  DOCKER="docker"
elif command -v docker >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
  DOCKER="sudo -n docker"
elif ! command -v docker >/dev/null 2>&1; then
  warn "未检测到 docker，尝试自动安装（get.docker.com）…"
  curl -fsSL https://get.docker.com | sudo sh || die "docker 自动安装失败——请手动安装 docker 后重跑"
  sudo systemctl enable --now docker || true
  sudo usermod -aG docker "$USER" 2>/dev/null || true
  if docker info >/dev/null 2>&1; then DOCKER="docker"
  elif sudo -n docker info >/dev/null 2>&1; then DOCKER="sudo -n docker"
  else die "docker 已装但当前用户无权限——重新登录或执行 newgrp docker 后重跑"; fi
else
  die "docker 存在但守护进程不可用——请先启动 docker（systemctl start docker / Docker Desktop）"
fi

# ---------- 端口预检 ----------
for p in 6379 8080 9000 9100; do
  if $DOCKER ps --format '{{.Names}}' 2>/dev/null | grep -qE '^hengshu-(redis|console|router|hse)$'; then
    break   # 重装场景：老容器占用属正常，后面会替换
  fi
  if command -v ss >/dev/null 2>&1 && ss -tln 2>/dev/null | grep -q ":$p "; then
    die "端口 $p 被占用（非衡枢容器）——释放后重跑"
  fi
done

mkdir -p "$DIR/dist" "$DIR/data/redis" "$DIR/data/console" "$DIR/data/router"

# ---------- 下载 tar（断点续传；已存在且大小匹配则跳过） ----------
dl() {  # dl <file>
  local f="$1" tmp="$DIR/dist/$1"
  if [ -f "$tmp" ]; then
    local remote_size
    remote_size=$(curl -fsSIL "$BASE_URL/$f" 2>/dev/null | grep -i content-length | tail -1 | tr -d '\r' | awk '{print $2}')
    if [ -n "$remote_size" ] && [ "$(stat -c %s "$tmp" 2>/dev/null || echo 0)" = "$remote_size" ]; then
      log "跳过（已存在且大小一致）: $f"
      return 0
    fi
  fi
  log "下载 $f"
  curl -fSL --retry 3 -C - -o "$tmp" "$BASE_URL/$f" || die "下载失败: $f（检查网络/GitHub 可达性）"
}

if [ "$IMG_ONLY" = 0 ]; then
  # 平台组件：本机架构；agent 双架构都要（往异构节点推送用）
  for c in console router hse; do dl "$c-$ARCH.tar"; done
  dl "agent-$ARCH.tar"
  OTHER=$([ "$ARCH" = x86_64 ] && echo aarch64 || echo x86_64)
  dl "agent-$OTHER.tar"
fi

if [ "$WITH_IMAGE" = 1 ] || [ "$IMG_ONLY" = 1 ]; then
  # image-server 超 GitHub 单资产 2GB 上限 → 分卷发布，下载后 cat 拼装
  for a in x86_64 aarch64; do
    t="image-server-$a.tar"
    parts=$(curl -fsSL "https://api.github.com/repos/$REPO/releases/tags/$VERSION" 2>/dev/null \
            | grep -o "\"name\": \"$t\.part-[a-z]*\"" | wc -l || true)
    if [ "$parts" -gt 0 ] 2>/dev/null; then
      log "下载 $t（$parts 个分卷）"
      i=0
      for suffix in aa ab ac ad ae af ag ah; do
        [ "$i" -ge "$parts" ] && break
        dl "$t.part-$suffix"; i=$((i+1))
      done
      log "拼装 $t"
      cat "$DIR/dist/$t".part-* > "$DIR/dist/$t"
    elif [ "$WITH_IMAGE" = 1 ] || [ "$IMG_ONLY" = 1 ]; then
      # 兼容未分卷（小体积直接发布的情况）
      dl "$t"
    fi
  done
fi

[ "$IMG_ONLY" = 1 ] && { log "image-server tar 已进镜像库（$DIR/dist）——完成"; exit 0; }

# ---------- 装载镜像 ----------
for c in console router hse agent; do
  f="$DIR/dist/$c-$ARCH.tar"
  [ -f "$f" ] || die "缺 $f"
  log "装载 $c（$ARCH）"
  $DOCKER load -i "$f" | tail -1
done
# 另一架构的 agent 不用 load（它只是给异构节点推送的货物）

# ---------- 密钥/密码自动生成（零提问；全部打印+落 .env） ----------
LAN_IP="${HS_LAN_IP:-$(hostname -I 2>/dev/null | awk '{print $1}')}"
[ -n "$LAN_IP" ] || die "探测不到本机局域网 IP——用 HS_LAN_IP=x.x.x.x 环境变量指定后重跑"
rand_hex() { openssl rand -hex "$1"; }
ADMIN_PW="${HS_ADMIN_PASSWORD:-$(rand_hex 6)}"
SECRET_KEY="$(rand_hex 32)"
CRED_KEY="$(rand_hex 32)"
ROUTER_KEY="hs-$(rand_hex 16)"

log "生成 admin 密码 argon2 哈希（借 console 镜像，宿主机无需 python）"
HASH=$($DOCKER run --rm --entrypoint python hengshu/console:latest -c \
  "import sys; from argon2 import PasswordHasher; print(PasswordHasher().hash(sys.argv[1]))" "$ADMIN_PW")
[ -n "$HASH" ] || die "哈希生成失败"

# ---------- 起服务（幂等：先清旧容器） ----------
for n in hengshu-redis hengshu-console hengshu-router hengshu-hse; do
  $DOCKER rm -f "$n" >/dev/null 2>&1 || true
done

log "启动 redis（AOF 持久化）"
$DOCKER run -d --name hengshu-redis --restart unless-stopped -p 6379:6379 \
  -v "$DIR/data/redis:/data" "$REDIS_IMAGE" --appendonly yes --appendfsync everysec >/dev/null

log "启动 console :8080"
$DOCKER run -d --name hengshu-console --restart unless-stopped -p 8080:8080 \
  -e REDIS_URL="redis://$LAN_IP:6379/0" \
  -e REDIS_ADVERTISE="redis://$LAN_IP:6379/0" \
  -e ADMIN_PASSWORD_HASH="$HASH" \
  -e SECRET_KEY="$SECRET_KEY" \
  -e HENGSHU_CRED_KEY="$CRED_KEY" \
  -e INSTALL_TAR_DIR=/dist -e DATA_DIR=/data -e TERM_RECORD_DIR=/data/recordings \
  -v "$DIR/data/console:/data" -v "$DIR/dist:/dist" \
  hengshu/console:latest >/dev/null

log "启动 router :9000"
$DOCKER run -d --name hengshu-router --restart unless-stopped -p 9000:9000 \
  -e REDIS_URL="redis://$LAN_IP:6379/0" \
  -e HSE_URL="http://$LAN_IP:9100" \
  -e ROUTER_API_KEY="$ROUTER_KEY" \
  -e DATA_DIR=/opt/router/.data \
  -v "$DIR/data/router:/opt/router/.data" \
  hengshu/router:latest >/dev/null

log "启动 hse :9100"
$DOCKER run -d --name hengshu-hse --restart unless-stopped -p 9100:9100 \
  -e REDIS_URL="redis://$LAN_IP:6379/0" \
  hengshu/hse:latest >/dev/null

# ---------- 健康验收 ----------
log "等待服务就绪…"
ok=1
for i in $(seq 1 30); do
  sleep 2
  c=$(curl -fsS --max-time 3 http://127.0.0.1:8080/api/healthz 2>/dev/null || true)
  r=$(curl -fsS --max-time 3 http://127.0.0.1:9000/healthz 2>/dev/null || true)
  h=$(curl -fsS --max-time 3 http://127.0.0.1:9100/healthz 2>/dev/null || true)
  if printf '%s' "$c$r$h" | grep -q '"ok": *true' && [ -n "$c" ] && [ -n "$r" ] && [ -n "$h" ]; then
    ok=0; break
  fi
done
[ "$ok" = 0 ] || die "服务未就绪——docker logs hengshu-console / hengshu-router / hengshu-hse 看原因"

# ---------- 落盘 .env + 总结 ----------
umask 077
cat > "$DIR/.env" <<EOF
# 衡枢 HENGSHU $VERSION 安装凭证（请妥善保管，泄露=平台失陷）
HS_ADMIN_PASSWORD=$ADMIN_PW
ROUTER_API_KEY=$ROUTER_KEY
SECRET_KEY=$SECRET_KEY
HENGSHU_CRED_KEY=$CRED_KEY
LAN_IP=$LAN_IP
EOF

cat <<EOF

┌──────────────────────────────────────────────────────────────┐
│  衡枢 HENGSHU $VERSION 安装完成                              │
├──────────────────────────────────────────────────────────────┤
│  控制台:   http://$LAN_IP:8080                               
│  账号:     admin                                              
│  密码:     $ADMIN_PW                                          
│  API Key:  $ROUTER_KEY                                        
│  凭证备份: $DIR/.env（仅 root/属主可读）                      
└──────────────────────────────────────────────────────────────┘

接下来打开网页自主配置：
  1. 系统设置 → 授权：复制集群指纹 → 签发 license → 粘贴激活
  2. 节点管理 → 添加节点：纳管推理机（agent 离线包已在镜像库）
  3. 路由规则 / 语义引擎 / 多租户 / 模型库：按需配置
EOF

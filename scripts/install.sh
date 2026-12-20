#!/usr/bin/env bash
# 衡枢 HENGSHU 一键安装（Linux x86_64 / aarch64）
#
# 一键安装（GitHub 拉取）：
#   curl -fsSL https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.sh | bash
# 一键安装（Gitee 国内镜像，推荐国内网络）：
#   curl -fsSL https://gitee.com/xbohan/hengshu-platfrom/raw/main/scripts/install.sh | HS_SOURCE=gitee bash
#
# 选项：
#   --dir PATH              安装目录（默认 ~/hengshu；数据/配置/镜像库都在里面）
#   --arch x86_64|aarch64   强制架构（默认自动探测）
#   --with-image-server     同时拉取图像服务镜像 tar（大，约 13GB，跑图像生成才需要）
#   --image-server-only     只补拉图像服务 tar 进镜像库（已装过平台时用）
#
# 环境变量：HS_SOURCE github|gitee（下载源）｜ HS_DIR 安装目录 ｜ HS_VERSION 版本 ｜
#   HS_LAN_IP 本机 IP ｜ HS_ADMIN_PASSWORD 指定密码 ｜ HS_GITHUB_TOKEN 私有库回退 ｜
#   HS_MIRROR GitHub 镜像站前缀（资产 CDN 被拦时，如 https://gh-proxy.com/）｜ REDIS_IMAGE redis 镜像源
#
# 设计理念：安装零提问——密钥/密码全部自动生成并打印；License、语义引擎、
# 规则、租户、模型库等全部在安装完成后打开网页自行配置（见系统设置页）。
set -euo pipefail

VERSION="${HS_VERSION:-v1.3.0}"
# 下载源：HS_SOURCE=github（默认）| gitee（国内镜像，快）。image-server 分卷仅 GitHub 有（Gitee 附件限 100MB）
SOURCE="${HS_SOURCE:-github}"
GH_REPO="Richardszwz/hengshu-platfrom"
GE_REPO="xbohan/hengshu-platfrom"
# GitHub 镜像站前缀（GitHub 资产 CDN 被拦时用）：HS_MIRROR=https://gh-proxy.com/
#  raw/下载类 URL 全部加前缀；API（api.github.com）镜像站一般不支持，此时需 HS_GITHUB_TOKEN 走 API
MIRROR="${HS_MIRROR:-}"
_mirror() { [ -n "$MIRROR" ] && printf '%s%s' "$MIRROR" "$1" || printf '%s' "$1"; }
if [ "$SOURCE" = "gitee" ]; then
  REPO="$GE_REPO"
  API="https://gitee.com/api/v5/repos/${REPO}"
  BASE_URL="https://gitee.com/${REPO}/releases/download/${VERSION}"
else
  REPO="$GH_REPO"
  API="https://api.github.com/repos/${REPO}"
  BASE_URL="https://github.com/${REPO}/releases/download/${VERSION}"
fi
TOKEN="${HS_GITHUB_TOKEN:-}"   # 仓库已公开——无需 token；留接口供回退私有场景
DIR="${HS_DIR:-$HOME/hengshu}"
ARCH=""
WITH_IMAGE=0
IMG_ONLY=0
# redis 镜像默认走 daocloud 镜像站（docker.io 常被墙）；可用 REDIS_IMAGE 覆盖
REDIS_IMAGE="${REDIS_IMAGE:-docker.m.daocloud.io/library/redis:7}"

log()  { printf '[%s] \033[36m==>\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }
warn() { printf '[%s] \033[33m[!]\033[0m %s\n' "$(date +%H:%M:%S)" "$*"; }
die()  { printf '[%s] \033[31m[×]\033[0m %s\n' "$(date +%H:%M:%S)" "$*" >&2; exit 1; }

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

# ---------- 日志落盘（终端+文件双写；安装全程可追溯） ----------
mkdir -p "$DIR/dist"
LOG_FILE="$DIR/install.log"
exec > >(tee -a "$LOG_FILE") 2>&1
echo ""
echo "===== 衡枢 HENGSHU $VERSION 安装开始 $(date '+%F %T') ====="
echo "安装目录: $DIR ｜ 日志: $LOG_FILE"

# ---------- 架构探测 ----------
if [ -z "$ARCH" ]; then
  case "$(uname -m)" in
    x86_64|amd64)  ARCH=x86_64 ;;
    aarch64|arm64) ARCH=aarch64 ;;
    *) die "不支持的架构: $(uname -m)（可用 --arch 手动指定）" ;;
  esac
fi
[ "$ARCH" = "x86_64" ] || [ "$ARCH" = "aarch64" ] || die "--arch 只接受 x86_64/aarch64"
log "[1/6] 架构: $ARCH"

# ---------- docker ----------
DOCKER=""
if command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; then
  DOCKER="docker"
elif command -v docker >/dev/null 2>&1 && sudo -n docker info >/dev/null 2>&1; then
  DOCKER="sudo -n docker"
elif ! command -v docker >/dev/null 2>&1; then
  warn "未检测到 docker，尝试自动安装（get.docker.com）…"
  curl -fsSL https://get.docker.com -o get-docker.sh || die "get.docker.com 不可达——请手动安装 docker 后重跑"
  sudo sh get-docker.sh </dev/null || die "docker 自动安装失败——请手动安装 docker 后重跑"
  rm -f get-docker.sh
  sudo systemctl enable --now docker </dev/null || true
  sudo usermod -aG docker "$USER" 2>/dev/null || true
  if docker info >/dev/null 2>&1; then DOCKER="docker"
  elif sudo -n docker info >/dev/null 2>&1; then DOCKER="sudo -n docker"
  else die "docker 已装但当前用户无权限——重新登录或执行 newgrp docker 后重跑"; fi
else
  die "docker 存在但守护进程不可用——请先启动 docker（systemctl start docker / Docker Desktop）"
fi
log "[2/6] docker 可用（$DOCKER）"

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

# ---------- Release 资产清单（私有库带 token；公开库可省） ----------
ASSETS_JSON="$DIR/dist/.assets-$VERSION.json"
if [ -n "$TOKEN" ]; then
  curl -fsSL -H "Authorization: Bearer $TOKEN" -H "User-Agent: hs-install" \
    "$API/releases/tags/$VERSION" > "$ASSETS_JSON" \
    || die "release 资产清单获取失败（检查 HS_GITHUB_TOKEN 权限：需 repo 读）"
fi

# 资产名 → id（紧凑 JSON 里 id/node_id/name 相邻，单正则可靠）
asset_id() {
  grep -oE "\"id\":[0-9]+,\"node_id\":\"[^\"]*\",\"name\":\"$1\"" "$ASSETS_JSON" \
    | grep -oE '^"id":[0-9]+' | grep -oE '[0-9]+' | head -1
}

# ---------- 完整性清单（manifest：sha256+size，校验的唯一事实源） ----------
MANIFEST="$DIR/dist/manifest-$VERSION.txt"
fetch_manifest() {
  if [ -n "$TOKEN" ]; then
    local mid; mid=$(asset_id "manifest-$VERSION.txt")
    [ -n "$mid" ] || die "release 缺 manifest-$VERSION.txt"
    curl -fsSL -H "Authorization: Bearer $TOKEN" -H "Accept: application/octet-stream" \
      -o "$MANIFEST" "$API/releases/assets/$mid" || die "manifest 下载失败"
  else
    curl -fsSL -o "$MANIFEST" "$(_mirror "$BASE_URL/manifest-$VERSION.txt")" </dev/null || die "manifest 下载失败（GitHub 被拦时设 HS_MIRROR=https://gh-proxy.com/ 重跑）"
  fi
}
fetch_manifest
log "[3/6] 完整性清单 OK（$(grep -c '  ' "$MANIFEST") 个文件）"

mf_size() { awk -v f="$1" '$3==f {print $2}' "$MANIFEST"; }
mf_sha()  { awk -v f="$1" '$3==f {print $1}' "$MANIFEST"; }

verify_sha() {  # verify_sha <path> <name>
  local expect; expect=$(mf_sha "$2")
  [ -n "$expect" ] || return 0                      # 清单没收录就跳过校验
  # GNU sha256sum 对含反斜杠的文件名会在哈希前加 \ 转义前缀——剥掉（git-bash 路径实测坑）
  [ "$(sha256sum "$1" | awk '{print $1}' | sed 's/^\\//')" = "$expect" ]
}

# ---------- 下载 tar（下到临时文件→校验→转正；不用 -C - 续传） ----------
# 教训：-C - 对「API 302→S3 签名 URL」的资产接口续传不可靠（重定向后 Range 错位，
# 实测续传后文件比原包多 1.4MB 且哈希不符）——宁可重下，不要续错。
dl() {  # dl <file>
  # 注意：local f=.. tmp=..$f 单行链式声明里，tmp 展开时 f 尚未赋值（set -u 必炸）
  local f="$1"
  local tmp="$DIR/dist/$f"
  if [ -f "$tmp" ] && verify_sha "$tmp" "$f"; then
    log "跳过（已存在且 sha256 匹配）: $f"
    return 0
  fi
  local sz; sz=$(mf_size "$f")
  local szmb="?"
  [ -n "$sz" ] && szmb="$(awk "BEGIN{printf \"%.1f\", $sz/1048576}")MB"
  log "[4/6] 下载 $f（$szmb）…"
  local part="$tmp.download"
  rm -f "$part"
  local t0=$SECONDS
  if [ -n "$TOKEN" ]; then
    # 私有库：资产 API + octet-stream
    local aid; aid=$(asset_id "$f")
    [ -n "$aid" ] || die "release 里没有资产: $f"
    curl -fSL --retry 3 --progress-bar -H "Authorization: Bearer $TOKEN" -H "Accept: application/octet-stream" \
      -o "$part" "$API/releases/assets/$aid" </dev/null || die "下载失败: $f"
  else
    # 公开库：直链（支持 HS_MIRROR 镜像前缀）
    curl -fSL --retry 3 --progress-bar -o "$part" "$(_mirror "${DL_BASE:-$BASE_URL}/$f")" </dev/null || die "下载失败: $f（GitHub 被拦时设 HS_MIRROR=https://gh-proxy.com/ 重跑；私有库需 HS_GITHUB_TOKEN）"
  fi
  if verify_sha "$part" "$f"; then
    mv "$part" "$tmp"
    log "    ✓ $f（用时 $((SECONDS-t0))s，sha256 校验通过）"
  else
    rm -f "$part"; die "sha256 校验失败: $f（已删除，重跑会重下）"
  fi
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
  # Gitee 附件限 100MB 放不下分卷——gitee 源时这部分回落 GitHub 通道
  IMG_BASE="$BASE_URL"
  if [ "$SOURCE" = "gitee" ]; then
    # Gitee 附件限 100MB 放不下分卷——image-server 只在 GitHub；gitee 源时自动走
    # gh-proxy.com 镜像前缀（直连 GitHub 在国内常被掐；HS_MIRROR 显式设置时优先）
    warn "image-server 仅发布在 GitHub（Gitee 附件限 100MB）——该部分自动走 gh-proxy.com 镜像"
    IMG_BASE="https://gh-proxy.com/https://github.com/${GH_REPO}/releases/download/${VERSION}"
    [ -n "$MIRROR" ] && IMG_BASE="$BASE_URL"
  fi
  for a in x86_64 aarch64; do
    t="image-server-$a.tar"
    if [ -n "$TOKEN" ]; then
      parts=$(grep -oE "\"name\":\"$t\.part-[a-z]+\"" "$ASSETS_JSON" | wc -l)
    else
      # 公开模式不依赖 api.github.com（可能同样被拦）：逐个探测分卷直到 404
      parts=0
      for suffix in aa ab ac ad ae af ag ah; do
        if curl -fsIL --max-time 15 -o /dev/null "$(_mirror "$IMG_BASE/$t.part-$suffix")" </dev/null 2>/dev/null; then
          parts=$((parts+1))
        else
          break
        fi
      done
    fi
    if [ "${parts:-0}" -gt 0 ] 2>/dev/null; then
      log "下载 $t（$parts 个分卷）"
      i=0
      for suffix in aa ab ac ad ae af ag ah; do
        [ "$i" -ge "$parts" ] && break
        DL_BASE="$IMG_BASE" dl "$t.part-$suffix"; i=$((i+1))
      done
      log "拼装 $t"
      cat "$DIR/dist/$t".part-* > "$DIR/dist/$t" \
      && rm -f "$DIR/dist/$t".part-*
      # 拼装完整包校验（清单里收录的是整包 sha256）
      verify_sha "$DIR/dist/$t" "$t" || { rm -f "$DIR/dist/$t"; die "$t 拼装后 sha256 不符（已删除，重跑重下）"; }
      log "$t 拼装校验通过"
    else
      # 兼容未分卷（小体积直接发布的情况）
      DL_BASE="$IMG_BASE" dl "$t"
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
log "[5/6] 启动服务…"
for n in hengshu-redis hengshu-console hengshu-router hengshu-hse; do
  $DOCKER rm -f "$n" >/dev/null 2>&1 </dev/null || true
done

log "    redis（AOF 持久化；首次会拉镜像 $REDIS_IMAGE，拉取期间静默属正常）"
$DOCKER pull "$REDIS_IMAGE" </dev/null | tail -1 || die "redis 镜像拉取失败（网络不通可 REDIS_IMAGE=<可用镜像源> 后重跑）"
$DOCKER run -d --name hengshu-redis --restart unless-stopped -p 6379:6379 \
  -v "$DIR/data/redis:/data" "$REDIS_IMAGE" --appendonly yes --appendfsync everysec </dev/null >/dev/null

log "    console :8080"
$DOCKER run -d --name hengshu-console --restart unless-stopped -p 8080:8080 \
  -e REDIS_URL="redis://$LAN_IP:6379/0" \
  -e REDIS_ADVERTISE="redis://$LAN_IP:6379/0" \
  -e ADMIN_PASSWORD_HASH="$HASH" \
  -e SECRET_KEY="$SECRET_KEY" \
  -e HENGSHU_CRED_KEY="$CRED_KEY" \
  -e INSTALL_TAR_DIR=/dist -e DATA_DIR=/data -e TERM_RECORD_DIR=/data/recordings \
  -e LAN_IP="$LAN_IP" \
  -v "$DIR/data/console:/data" -v "$DIR/dist:/dist" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  hengshu/console:latest </dev/null >/dev/null

log "    router :9000"
$DOCKER run -d --name hengshu-router --restart unless-stopped -p 9000:9000 \
  -e REDIS_URL="redis://$LAN_IP:6379/0" \
  -e HSE_URL="http://$LAN_IP:9100" \
  -e ROUTER_API_KEY="$ROUTER_KEY" \
  -e DATA_DIR=/opt/router/.data \
  -v "$DIR/data/router:/opt/router/.data" \
  hengshu/router:latest </dev/null >/dev/null

log "    hse :9100"
$DOCKER run -d --name hengshu-hse --restart unless-stopped -p 9100:9100 \
  -e REDIS_URL="redis://$LAN_IP:6379/0" \
  hengshu/hse:latest </dev/null >/dev/null

# ---------- 健康验收 ----------
log "[6/6] 等待服务就绪（最多 60s，每个点=一次重试）…"
ok=1
for i in $(seq 1 30); do
  printf '.'
  sleep 2
  c=$(curl -fsS --max-time 3 http://127.0.0.1:8080/api/healthz 2>/dev/null </dev/null || true)
  r=$(curl -fsS --max-time 3 http://127.0.0.1:9000/healthz 2>/dev/null </dev/null || true)
  h=$(curl -fsS --max-time 3 http://127.0.0.1:9100/healthz 2>/dev/null </dev/null || true)
  if printf '%s' "$c$r$h" | grep -q '"ok": *true' && [ -n "$c" ] && [ -n "$r" ] && [ -n "$h" ]; then
    ok=0; break
  fi
done
echo ""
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
│  安装日志: $DIR/install.log                                   
└──────────────────────────────────────────────────────────────┘

接下来打开网页自主配置：
  1. 系统设置 → 授权：复制集群指纹 → 签发 license → 粘贴激活
  2. 节点管理 → 添加节点：纳管推理机（agent 离线包已在镜像库）
  3. 路由规则 / 语义引擎 / 多租户 / 模型库：按需配置
EOF

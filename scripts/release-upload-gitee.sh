#!/usr/bin/env bash
# 把 dist/ 核心交付 tar（≤100MB）+ manifest 推到 Gitee Release（国内镜像，幂等）
# Gitee 附件限 100MB——核心 8 包全过；image-server 分卷超限不上传（留 GitHub Release）。
# 用法: bash scripts/release-upload-gitee.sh [tag]   （默认 v1.3.0）
set -euo pipefail
cd "$(dirname "$0")/.."

TAG="${1:-v1.3.0}"
REPO="xbohan/hengshu-platfrom"
API="https://gitee.com/api/v5/repos/$REPO"

CRED=$(printf "protocol=https\nhost=gitee.com\n\n" | git credential fill)
GU=$(echo "$CRED" | awk -F= '/^username=/{print $2}')
GP=$(echo "$CRED" | awk -F= '/^password=/{print $2}')
[ -n "$GU" ] && [ -n "$GP" ] || { echo "× git credential 里没有 gitee.com 凭证"; exit 1; }
AUTH=(-u "$GU:$GP")

echo "==> 获取/创建 Gitee release $TAG"
# Gitee 配额教训：附件总量限 1GB，且同名上传=追加不替换——逐文件幂等会攒副本撑爆配额。
# 因此本脚本默认「删旧 release→重建→全量上传」（附件随 release 删除释放）；--resume 才续传。
# 探测链 grep 找不到会非零（release 不存在是正常分支），不能触发 set -e
RID=$(curl -sSL "${AUTH[@]}" "$API/releases/tags/$TAG" | grep -oE '"id":[0-9]+' | head -1 | grep -oE '[0-9]+' || true)
if [ -n "$RID" ] && [ "${2:-}" != "--resume" ]; then
  echo "   删除旧 release $RID（释放附件配额，避免同名副本堆积）"
  curl -fsSL "${AUTH[@]}" -X DELETE "$API/releases/$RID" >/dev/null
  sleep 3
  RID=""
fi
if [ -z "$RID" ]; then
  BODY=".gitee-rel-body-$$.json"
  printf '{"tag_name":"%s","name":"衡枢 HENGSHU %s","body":"气隙交付 tar（双架构核心包，国内镜像）。一键安装见 scripts/install.sh","target_commitish":"main"}' "$TAG" "$TAG" > "$BODY"
  RID=$(curl -fsSL "${AUTH[@]}" -X POST -H "Content-Type: application/json; charset=utf-8" \
        --data-binary @"$BODY" "$API/releases" | grep -oE '"id":[0-9]+' | head -1 | grep -oE '[0-9]+')
  rm -f "$BODY"
fi
[ -n "$RID" ] || { echo "× release 创建失败"; exit 1; }
echo "release id: $RID"

# 现有附件（幂等跳过）
EXISTING=$(curl -fsSL "${AUTH[@]}" "$API/releases/$RID" | grep -oE '"name":"[^"]+"' | sed 's/"name":"//;s/"//' || true)

upload() {  # upload <local> <name>
  local path="$1" name="$2"
  if echo "$EXISTING" | grep -qx "$name"; then
    echo "   跳过（已存在）: $name"
    return 0
  fi
  echo "   上传 $name（$(awk "BEGIN{printf \"%.1f\", $(stat -c %s "$path")/1048576}")MB）…"
  curl -fsSL --retry 2 "${AUTH[@]}" -X POST \
       -F "file=@$path" "$API/releases/$RID/attach_files" | grep -oE '"name":"[^"]+"' | head -1 || true
}

for c in agent router console hse; do
  for a in x86_64 aarch64; do
    f="dist/$c-$a.tar"
    [ -f "$f" ] && upload "$f" "$c-$a.tar"
  done
done
[ -f "dist/manifest-$TAG.txt" ] && upload "dist/manifest-$TAG.txt" "manifest-$TAG.txt"

echo "OK: https://gitee.com/$REPO/releases/$TAG"

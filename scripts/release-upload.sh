#!/usr/bin/env bash
# 把 dist/ 交付 tar 推到 GitHub Release（幂等：大小一致的资产跳过，不匹配的重传）
# 前置：git credential 里已有 github.com 的 token（推送过即存在）
# 用法: bash scripts/release-upload.sh [tag]    （默认 v1.3.0）
set -euo pipefail
cd "$(dirname "$0")/.."

TAG="${1:-v1.3.0}"
REPO="Richardszwz/hengshu-platfrom"
API="https://api.github.com/repos/$REPO"
UPLOAD="https://uploads.github.com/repos/$REPO"

TOKEN=$(printf "protocol=https\nhost=github.com\n\n" | git credential fill | awk -F= '/^password=/{print $2}')
[ -n "$TOKEN" ] || { echo "× git credential 里没有 github.com token"; exit 1; }
AUTH="Authorization: Bearer $TOKEN"

echo "==> 获取/创建 release $TAG"
PYBIN=$(command -v python3 || command -v python || echo "D:/hengshu/.venv/Scripts/python.exe")
# 探测不带 -f：404（release 不存在）是正常分支，不能让它触发 set -e
RID=$(curl -sSL -H "$AUTH" "$API/releases/tags/$TAG" 2>/dev/null | grep -o '"id": *[0-9]*' | head -1 | awk '{print $2}')
if [ -z "$RID" ]; then
  # 中文 body 走文件（git-bash curl 直接传中文会变 GBK → GitHub 400）
  # 注意 mktemp 的 /tmp 是 MSYS 路径，原生 curl 读不到——文件放工作区
  BODY=".release-body-$$.json"
  printf '{"tag_name":"%s","name":"衡枢 HENGSHU %s","body":"气隙交付 tar 包（双架构）。一键安装见 scripts/install.sh / install.ps1","draft":false,"prerelease":false}' "$TAG" "$TAG" > "$BODY"
  RID=$(curl -fsSL -X POST -H "$AUTH" -H "Content-Type: application/json; charset=utf-8" \
        --data-binary @"$BODY" \
        "$API/releases" | grep -o '"id": *[0-9]*' | head -1 | awk '{print $2}')
  rm -f "$BODY"
fi
[ -n "$RID" ] || { echo "× release 创建失败"; exit 1; }
echo "release id: $RID"

# 现有资产清单（python 解析紧凑 JSON，awk 行式解析会被嵌套 uploader 对象切断）
curl -fsSL -H "$AUTH" "$API/releases/$RID/assets?per_page=100" > ".assets-$$.json"
EXISTING=$("$PYBIN" -c "
import json,sys
for a in json.load(open('.assets-$$.json')):
    print(a['name'], a['size'], a['id'])
")
rm -f ".assets-$$.json"

upload() {  # upload <local_path> <asset_name>
  local path="$1" name="$2" size
  size=$(stat -c %s "$path")
  local row; row=$(echo "$EXISTING" | awk -v n="$name" '$1==n {print}')
  if [ -n "$row" ]; then
    local rsize rid
    rsize=$(echo "$row" | awk '{print $2}'); rid=$(echo "$row" | awk '{print $3}')
    if [ "$rsize" = "$size" ]; then echo "   跳过（已存在且大小一致）: $name"; return 0; fi
    echo "   重传（大小不符）: $name"
    curl -fsSL -X DELETE -H "$AUTH" "$API/releases/assets/$rid" >/dev/null
  fi
  echo "   上传 $name（$(awk "BEGIN{printf \"%.1f\", $size/1048576}")MB）…"
  curl -fsSL --retry 3 -X POST -H "$AUTH" -H "Content-Type: application/octet-stream" \
       --data-binary @"$path" "$UPLOAD/releases/$RID/assets?name=$name" | grep -o '"state": "[^"]*"' | head -1 || true
}

for c in agent router console hse; do
  for a in x86_64 aarch64; do
    f="dist/$c-$a.tar"
    [ -f "$f" ] && upload "$f" "$c-$a.tar"
  done
done

# image-server 超 2GB/资产上限 → 分卷（1900MB/卷）
for a in x86_64 aarch64; do
  t="dist/image-server-$a.tar"
  [ -f "$t" ] || continue
  if [ ! -f "$t.part-aa" ]; then
    echo "==> 分卷 $t"
    split -b 1900m "$t" "$t.part-"
  fi
  for p in "$t".part-*; do
    [ -f "$p" ] && upload "$p" "$(basename "$p")"
  done
done

# 完整性清单（sha256+size，最后上传）：安装脚本靠它做跳过判定与下载校验
MF="dist/manifest-$TAG.txt"
echo "==> 生成清单 $MF"
( cd dist && for f in *.tar *.tar.part-*; do
    [ -f "$f" ] || continue
    printf '%s  %s  %s\n' "$(sha256sum "$f" | awk '{print $1}')" "$(stat -c %s "$f")" "$f"
  done | sort -k3 > "manifest-$TAG.txt" )
upload "$MF" "$(basename "$MF")"

echo "OK: https://github.com/$REPO/releases/tag/$TAG"

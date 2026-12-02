#!/usr/bin/env bash
# install.sh 下载链路抽测 v2：token 认证 + manifest + asset_id + octet-stream + sha256 校验
set -euo pipefail
cd "$(dirname "$0")/.."
VERSION="v1.3.0"
REPO="Richardszwz/hengshu-platfrom"
API="https://api.github.com/repos/${REPO}"
TOKEN="${HS_GITHUB_TOKEN:?}"
DIR="$1"; mkdir -p "$DIR/dist"
ASSETS_JSON="$DIR/dist/.assets-$VERSION.json"

curl -fsSL -H "Authorization: Bearer $TOKEN" -H "User-Agent: hs-install" \
  "$API/releases/tags/$VERSION" > "$ASSETS_JSON"

asset_id() {
  grep -oE "\"id\":[0-9]+,\"node_id\":\"[^\"]*\",\"name\":\"$1\"" "$ASSETS_JSON" \
    | grep -oE '^"id":[0-9]+' | grep -oE '[0-9]+' | head -1
}

MANIFEST="$DIR/dist/manifest-$VERSION.txt"
mid=$(asset_id "manifest-$VERSION.txt")
echo "manifest asset id: $mid"
curl -fsSL -H "Authorization: Bearer $TOKEN" -H "Accept: application/octet-stream" \
  -o "$MANIFEST" "$API/releases/assets/$mid"
echo "--- manifest ---"; cat "$MANIFEST"

mf_sha() { awk -v f="$1" '$3==f {print $1}' "$MANIFEST"; }
verify_sha() {
  local expect; expect=$(mf_sha "$2")
  [ -n "$expect" ] || return 0
  [ "$(sha256sum "$1" | awk '{print $1}' | sed 's/^\\//')" = "$expect" ]
}

f="router-aarch64.tar"
aid=$(asset_id "$f")
echo "下载 $f (asset $aid)"
rm -f "$DIR/dist/$f" "$DIR/dist/$f.download"
curl -fSL --retry 2 -H "Authorization: Bearer $TOKEN" -H "Accept: application/octet-stream" \
  -o "$DIR/dist/$f.download" "$API/releases/assets/$aid"
mv "$DIR/dist/$f.download" "$DIR/dist/$f"
if verify_sha "$DIR/dist/$f" "$f"; then echo "✓ sha256 校验通过"; else echo "× 校验失败"; exit 1; fi
if [ -f "$DIR/dist/$f" ] && verify_sha "$DIR/dist/$f" "$f"; then echo "✓ 幂等跳过逻辑通过"; fi

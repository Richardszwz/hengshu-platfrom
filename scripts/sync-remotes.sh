#!/usr/bin/env bash
# 双平台同步推送：GitHub（origin，走代理）+ Gitee（gitee，直连）。
# 用法：bash scripts/sync-remotes.sh [branch]（缺省当前分支，tags 同推）
# Gitee 令牌从 ~/.git-credentials 读取（https://xbohan:<token>@gitee.com 行），不落库。
set -euo pipefail
cd "$(dirname "$0")/.."
BRANCH="${1:-$(git rev-parse --abbrev-ref HEAD)}"

echo "== GitHub (origin) =="
git -c http.proxy=http://127.0.0.1:7897 -c credential.helper= -c credential.helper=store \
    push origin "$BRANCH" --tags

echo "== Gitee =="
# 从 credential store 拼带凭证的 URL（token 不进 .git/config）
GITEE_CRED=$(grep -o 'https://[^@]*@gitee\.com' ~/.git-credentials | head -1 \
             | sed 's|https://||; s|@gitee.com||')
if [ -z "$GITEE_CRED" ]; then
    echo "!! ~/.git-credentials 缺少 gitee.com 条目" >&2; exit 1
fi
git -c http.proxy= push "https://${GITEE_CRED}@gitee.com/xbohan/hengshu-platfrom.git" \
    "$BRANCH" --tags
echo "== 双平台同步完成 =="

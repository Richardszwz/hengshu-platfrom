#!/usr/bin/env bash
# 衡枢 HENGSHU 桌面端 Linux 版构建（在目标架构的 Linux 上跑：Spark=aarch64，服务器=x86_64）
# 产物：desktop/src-tauri/target/release/bundle/{deb,appimage}/
# 用法: bash desktop/build-linux.sh
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==> [1/5] 系统依赖（webkit2gtk 等，需 sudo）"
sudo apt-get update -qq
sudo apt-get install -y -qq build-essential curl wget file libwebkit2gtk-4.1-dev \
  libayatana-appindicator3-dev librsvg2-dev libssl-dev patchelf 2>&1 | tail -1

echo "==> [2/5] Node.js（如无）"
if ! command -v node >/dev/null; then
  curl -fsSL https://deb.nodesource.com/setup_20.x | sudo -E bash - >/dev/null 2>&1 || true
  command -v node >/dev/null || sudo apt-get install -y nodejs
fi
node --version

echo "==> [3/5] Rust（如无，走 rsproxy 国内镜像）"
if ! command -v cargo >/dev/null; then
  export RUSTUP_DIST_SERVER=https://rsproxy.cn RUSTUP_UPDATE_ROOT=https://rsproxy.cn/rustup
  curl --proto '=https' --tlsv1.2 -sSf https://rsproxy.cn/rustup-init.sh | sh -s -- -y --profile minimal
  source "$HOME/.cargo/env"
fi
source "$HOME/.cargo/env" 2>/dev/null || export PATH="$HOME/.cargo/bin:$PATH"
cargo --version
# crates 国内镜像
if [ ! -f "$HOME/.cargo/config.toml" ]; then
  cat > "$HOME/.cargo/config.toml" <<'EOF'
[source.crates-io]
replace-with = 'rsproxy-sparse'
[source.rsproxy-sparse]
registry = "sparse+https://rsproxy.cn/index/"
[net]
git-fetch-with-cli = true
EOF
fi

echo "==> [4/5] 前端依赖 + 资源同步"
bash desktop/sync-resources.sh
cd desktop
npm install --registry=https://registry.npmmirror.com 2>&1 | tail -1

echo "==> [5/5] 打包（deb + AppImage）"
npm run tauri build 2>&1 | tail -3
echo
echo "✓ 产物："
ls -la src-tauri/target/release/bundle/deb/*.deb src-tauri/target/release/bundle/appimage/*.AppImage 2>/dev/null || true

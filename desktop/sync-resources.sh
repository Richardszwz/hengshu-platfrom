# 衡枢桌面端资源同步：APP 打包前把最新的一键安装脚本拷进 Tauri resources
# 用法: bash desktop/sync-resources.sh
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p desktop/src-tauri/resources
cp scripts/install.sh desktop/src-tauri/resources/install.sh
cp scripts/install.ps1 desktop/src-tauri/resources/install.ps1
cp desktop/cleanup.ps1 desktop/src-tauri/resources/cleanup.ps1
echo "✓ resources 已同步（install.sh / install.ps1 / cleanup.ps1）"

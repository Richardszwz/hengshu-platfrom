@echo off
REM 衡枢 HENGSHU 桌面端 Windows 一键构建（产出 NSIS 安装包）
REM 用法: desktop\build-windows.bat
REM 前置: Node 20+ / Rust stable-msvc / VS Build Tools (VCTools+Win11SDK)
REM 环境坑（已内置对策）:
REM   1. 系统代理挂着但代理没跑 -> cargo 连不上 -> NO_PROXY=* 强制直连
REM   2. schannel 证书吊销检查离线失败 -> ~/.cargo/config.toml [http] check-revoke=false
REM   3. crates 走 rsproxy.cn 国内镜像（config.toml 已配）
setlocal
cd /d %~dp0
set PATH=%USERPROFILE%\.cargo\bin;%PATH%
set NO_PROXY=*
set no_proxy=*
set HTTP_PROXY=
set HTTPS_PROXY=

echo ==^> 同步安装脚本资源
bash sync-resources.sh

echo ==^> 前端依赖
call npm install --registry=https://registry.npmmirror.com || exit /b 1

echo ==^> 构建（MSVC 工具链）
call rustup default stable-x86_64-pc-windows-msvc
call npm run tauri build || exit /b 1

echo.
echo 产物:
dir /b src-tauri\target\release\bundle\nsis\*.exe
endlocal

# 衡枢 HENGSHU 卸载清理（NSIS 卸载钩子调用，全程静默容错）
# 清理：docker 容器 → docker 镜像 → 平台安装目录 → WebView 数据 → 注册表标记
$ErrorActionPreference = 'SilentlyContinue'

# 1. 平台容器（docker 不在/没跑都跳过）
if (Get-Command docker -ErrorAction SilentlyContinue) {
    docker rm -f hengshu-console hengshu-router hengshu-hse hengshu-redis 2>$null | Out-Null
    docker rmi hengshu/console hengshu/router hengshu/hse hengshu/agent 2>$null | Out-Null
}

# 2. 平台安装目录（注册表 InstallDir 优先，回退默认 ~\hengshu）
#    安全闸：目录里必须同时有 dist\ 和 data\ 才删——防注册表被改后误删用户目录
$dir = (Get-ItemProperty 'HKCU:\SOFTWARE\HENGSHU' -Name InstallDir).InstallDir
if (-not $dir) { $dir = Join-Path $env:USERPROFILE 'hengshu' }
if ((Test-Path (Join-Path $dir 'dist')) -and (Test-Path (Join-Path $dir 'data'))) {
    Remove-Item -Recurse -Force $dir
}

# 3. WebView2 用户数据（登录态/缓存）
Remove-Item -Recurse -Force (Join-Path $env:LOCALAPPDATA 'com.bohan.hengshu')

# 4. 注册表标记
Remove-Item 'HKCU:\SOFTWARE\HENGSHU' -Recurse

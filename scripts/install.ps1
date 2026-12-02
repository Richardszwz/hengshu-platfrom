# 衡枢 HENGSHU 一键安装（Windows 10/11，需 Docker Desktop）
#
# 一键安装（PowerShell，GitHub 拉取）：
#   irm https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.ps1 | iex
#
# 可选项（环境变量，设置后再跑）：
#   $env:HS_DIR="D:\hengshu"     安装目录（默认 ~\hengshu）
#   $env:HS_VERSION="v1.3.0"     版本
#   $env:HS_ADMIN_PASSWORD="..." 指定 admin 密码（默认随机生成并打印）
#   $env:HS_WITH_IMAGE_SERVER="1" 同时拉取图像服务镜像 tar（约 13GB，跑图像生成才需要）
#
# 设计理念：安装零提问——密钥/密码自动生成并打印；License、语义引擎、规则、
# 租户、模型库等全部在安装完成后打开网页自行配置（系统设置页）。
$ErrorActionPreference = "Stop"

$Version = if ($env:HS_VERSION) { $env:HS_VERSION } else { "v1.3.0" }
$Repo = "Richardszwz/hengshu-platfrom"
$BaseUrl = "https://github.com/$Repo/releases/download/$Version"
$Dir = if ($env:HS_DIR) { $env:HS_DIR } else { Join-Path $env:USERPROFILE "hengshu" }
$WithImage = ($env:HS_WITH_IMAGE_SERVER -eq "1")
$RedisImage = if ($env:REDIS_IMAGE) { $env:REDIS_IMAGE } else { "docker.m.daocloud.io/library/redis:7" }

function Log($m)  { Write-Host "==> $m" -ForegroundColor Cyan }
function Warn($m) { Write-Host "[!] $m" -ForegroundColor Yellow }
function Die($m)  { Write-Host "[x] $m" -ForegroundColor Red; exit 1 }

# ---------- Docker Desktop ----------
function Test-Docker { try { docker version --format '{{.Server.Version}}' 2>$null | Out-Null; return $true } catch { return $false } }
if (-not (Test-Docker)) {
    $dd = "C:\Program Files\Docker\Docker\Docker Desktop.exe"
    if (Test-Path $dd) {
        Warn "Docker Desktop 未运行，正在拉起…"
        Start-Process $dd
        $ok = $false
        foreach ($i in 1..40) { Start-Sleep 5; if (Test-Docker) { $ok = $true; break } }
        if (-not $ok) { Die "Docker Desktop 启动超时——手动启动后重跑" }
    } else {
        Die "未安装 Docker Desktop——请先安装: https://www.docker.com/products/docker-desktop/"
    }
}

# ---------- 架构 ----------
$arch = "x86_64"
if ($env:PROCESSOR_ARCHITECTURE -match "ARM64") { $arch = "aarch64" }

New-Item -ItemType Directory -Force -Path "$Dir\dist","$Dir\data\redis","$Dir\data\console","$Dir\data\router" | Out-Null

# ---------- 下载（curl.exe 续传；大小一致跳过） ----------
function Get-Tar($f) {
    $dst = Join-Path "$Dir\dist" $f
    if (Test-Path $dst) {
        try {
            $head = curl.exe -fsSIL "$BaseUrl/$f" | Select-String -Pattern "content-length"
            $remote = [int64]($head.ToString().Split()[-1].Trim())
            if ((Get-Item $dst).Length -eq $remote) { Log "跳过（已存在）: $f"; return }
        } catch { }
    }
    Log "下载 $f"
    curl.exe -fSL --retry 3 -C - -o $dst "$BaseUrl/$f"
    if ($LASTEXITCODE -ne 0) { Die "下载失败: $f（检查网络/GitHub 可达性）" }
}

foreach ($c in @("console","router","hse","agent")) { Get-Tar "$c-$arch.tar" }
$other = if ($arch -eq "x86_64") { "aarch64" } else { "x86_64" }
Get-Tar "agent-$other.tar"   # 另一架构 agent 入镜像库（推异构节点用）

if ($WithImage) {
    foreach ($a in @("x86_64","aarch64")) {
        $t = "image-server-$a.tar"
        $rel = curl.exe -fsSL "https://api.github.com/repos/$Repo/releases/tags/$Version" | ConvertFrom-Json
        $parts = @($rel.assets | Where-Object { $_.name -like "$t.part-*" })
        if ($parts.Count -gt 0) {
            Log "下载 $t（$($parts.Count) 个分卷）"
            foreach ($p in ($parts | Sort-Object name)) { Get-Tar $p.name }
            Log "拼装 $t"
            $srcs = ($parts | Sort-Object name | ForEach-Object { Join-Path "$Dir\dist" $_.name })
            $out = [System.IO.File]::Create((Join-Path "$Dir\dist" $t))
            try { foreach ($s in $srcs) { $b = [System.IO.File]::OpenRead($s); try { $b.CopyTo($out) } finally { $b.Close() } } }
            finally { $out.Close() }
        } else { Get-Tar $t }
    }
}

# ---------- 装载 ----------
foreach ($c in @("console","router","hse","agent")) {
    Log "装载 $c（$arch）"
    docker load -i (Join-Path "$Dir\dist" "$c-$arch.tar") | Select-Object -Last 1
}

# ---------- 密钥/密码自动生成 ----------
function New-Hex($n) {
    $b = New-Object byte[] $n
    [System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
    ($b | ForEach-Object { $_.ToString("x2") }) -join ""
}
$AdminPw = if ($env:HS_ADMIN_PASSWORD) { $env:HS_ADMIN_PASSWORD } else { (New-Hex 6) }
$SecretKey = New-Hex 32
$CredKey = New-Hex 32
$RouterKey = "hs-$(New-Hex 16)"

# 本机局域网 IP（取第一个有默认网关的 IPv4）
$LanIp = if ($env:HS_LAN_IP) { $env:HS_LAN_IP } else {
    (Get-NetRoute -DestinationPrefix "0.0.0.0/0" | Sort-Object RouteMetric | Select-Object -First 1 |
      ForEach-Object { (Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv4).IPAddress })
}
if (-not $LanIp) { Die "探测不到局域网 IP——`$env:HS_LAN_IP='x.x.x.x' 后重跑" }

Log "生成 admin 密码 argon2 哈希"
$Hash = docker run --rm --entrypoint python hengshu/console:latest -c "import sys; from argon2 import PasswordHasher; print(PasswordHasher().hash(sys.argv[1]))" $AdminPw
if (-not $Hash) { Die "哈希生成失败" }

# ---------- 起服务（幂等） ----------
foreach ($n in @("hengshu-redis","hengshu-console","hengshu-router","hengshu-hse")) {
    docker rm -f $n 2>$null | Out-Null
}
$DDir = $Dir -replace "\\","/"

Log "启动 redis（AOF 持久化）"
docker run -d --name hengshu-redis --restart unless-stopped -p 6379:6379 `
  -v "$DDir/data/redis:/data" $RedisImage --appendonly yes --appendfsync everysec | Out-Null

Log "启动 console :8080"
docker run -d --name hengshu-console --restart unless-stopped -p 8080:8080 `
  -e "REDIS_URL=redis://${LanIp}:6379/0" -e "REDIS_ADVERTISE=redis://${LanIp}:6379/0" `
  -e "ADMIN_PASSWORD_HASH=$Hash" -e "SECRET_KEY=$SecretKey" -e "HENGSHU_CRED_KEY=$CredKey" `
  -e "INSTALL_TAR_DIR=/dist" -e "DATA_DIR=/data" -e "TERM_RECORD_DIR=/data/recordings" `
  -v "$DDir/data/console:/data" -v "$DDir/dist:/dist" `
  hengshu/console:latest | Out-Null

Log "启动 router :9000"
docker run -d --name hengshu-router --restart unless-stopped -p 9000:9000 `
  -e "REDIS_URL=redis://${LanIp}:6379/0" -e "HSE_URL=http://${LanIp}:9100" `
  -e "ROUTER_API_KEY=$RouterKey" -e "DATA_DIR=/opt/router/.data" `
  -v "$DDir/data/router:/opt/router/.data" `
  hengshu/router:latest | Out-Null

Log "启动 hse :9100"
docker run -d --name hengshu-hse --restart unless-stopped -p 9100:9100 `
  -e "REDIS_URL=redis://${LanIp}:6379/0" hengshu/hse:latest | Out-Null

# ---------- 验收 ----------
Log "等待服务就绪…"
$ready = $false
foreach ($i in 1..30) {
    Start-Sleep 2
    try {
        $c = Invoke-RestMethod "http://127.0.0.1:8080/api/healthz" -TimeoutSec 3
        $r = Invoke-RestMethod "http://127.0.0.1:9000/healthz" -TimeoutSec 3
        $h = Invoke-RestMethod "http://127.0.0.1:9100/healthz" -TimeoutSec 3
        if ($c.ok -and $r.ok -and $h.ok) { $ready = $true; break }
    } catch { }
}
if (-not $ready) { Die "服务未就绪——docker logs hengshu-console / hengshu-router / hengshu-hse 看原因" }

# ---------- .env + 总结 ----------
@"
# 衡枢 HENGSHU $Version 安装凭证（请妥善保管，泄露=平台失陷）
HS_ADMIN_PASSWORD=$AdminPw
ROUTER_API_KEY=$RouterKey
SECRET_KEY=$SecretKey
HENGSHU_CRED_KEY=$CredKey
LAN_IP=$LanIp
"@ | Out-File -Encoding utf8 "$Dir\.env"

Write-Host ""
Write-Host "+------------------------------------------------------------+" -ForegroundColor Green
Write-Host "  衡枢 HENGSHU $Version 安装完成" -ForegroundColor Green
Write-Host "+------------------------------------------------------------+" -ForegroundColor Green
Write-Host "  控制台:   http://${LanIp}:8080"
Write-Host "  账号:     admin"
Write-Host "  密码:     $AdminPw"
Write-Host "  API Key:  $RouterKey"
Write-Host "  凭证备份: $Dir\.env"
Write-Host ""
Write-Host "接下来打开网页自主配置："
Write-Host "  1. 系统设置 → 授权：复制集群指纹 → 签发 license → 粘贴激活"
Write-Host "  2. 节点管理 → 添加节点：纳管推理机（agent 离线包已在镜像库）"
Write-Host "  3. 路由规则 / 语义引擎 / 多租户 / 模型库：按需配置"

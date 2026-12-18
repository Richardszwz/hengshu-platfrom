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
# 租户、模型库等全部在安装完成后打开网页自主配置（系统设置页）。
$ErrorActionPreference = "Stop"

$Version = if ($env:HS_VERSION) { $env:HS_VERSION } else { "v1.3.0" }
# 下载源：HS_SOURCE=github（默认）| gitee（国内镜像，快约 40 倍）
$Source = if ($env:HS_SOURCE) { $env:HS_SOURCE } else { "github" }
$GhRepo = "Richardszwz/hengshu-platfrom"
$GeRepo = "xbohan/hengshu-platfrom"
if ($Source -eq "gitee") {
    $Repo = $GeRepo
    $Api = "https://gitee.com/api/v5/repos/$Repo"
    $BaseUrl = "https://gitee.com/$Repo/releases/download/$Version"
} else {
    $Repo = $GhRepo
    $Api = "https://api.github.com/repos/$Repo"
    $BaseUrl = "https://github.com/$Repo/releases/download/$Version"
}
$Token = $env:HS_GITHUB_TOKEN   # 仓库已公开——无需 token；留接口供回退私有场景（token 路径仅 GitHub）
$Mirror = $env:HS_MIRROR        # GitHub 镜像站前缀（资产 CDN 被拦时，如 https://gh-proxy.com/）
function Mirror-Url($u) { if ($Mirror) { return "$Mirror$u" } else { return $u } }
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

# ---------- 日志落盘（终端+文件双写） ----------
Start-Transcript -Path "$Dir\install.log" -Append | Out-Null
Log "衡枢 HENGSHU $Version 安装开始（目录: $Dir；日志: $Dir\install.log）"
Log "[1/6] 架构: $arch"

# ---------- Release 清单（私有库带 token）+ manifest（sha256 事实源） ----------
$AssetsJson = Join-Path "$Dir\dist" ".assets-$Version.json"
$Headers = @{}
if ($Token) {
    $Headers = @{ Authorization = "Bearer $Token"; "User-Agent" = "hs-install" }
    curl.exe --connect-timeout 15 -fsSL -H "Authorization: Bearer $Token" -H "User-Agent: hs-install" "$Api/releases/tags/$Version" -o $AssetsJson
    if ($LASTEXITCODE -ne 0) { Die "release 资产清单获取失败（检查 HS_GITHUB_TOKEN 权限：需 repo 读）" }
}

function Get-AssetId($name) {
    $m = [regex]::Match((Get-Content $AssetsJson -Raw), '"id":(\d+),"node_id":"[^"]*","name":"' + [regex]::Escape($name) + '"')
    if ($m.Success) { return $m.Groups[1].Value } else { return $null }
}

# manifest 下载（sha256+size 清单）
$Manifest = Join-Path "$Dir\dist" "manifest-$Version.txt"
if ($Token) {
    $mid = Get-AssetId "manifest-$Version.txt"
    if (-not $mid) { Die "release 缺 manifest-$Version.txt" }
    curl.exe --connect-timeout 15 -fsSL -H "Authorization: Bearer $Token" -H "Accept: application/octet-stream" -o $Manifest "$Api/releases/assets/$mid"
    if ($LASTEXITCODE -ne 0) { Die "manifest 下载失败" }
} else {
    curl.exe --connect-timeout 15 -fsSL -o $Manifest (Mirror-Url "$BaseUrl/manifest-$Version.txt")
    if ($LASTEXITCODE -ne 0) { Die "manifest 下载失败（GitHub 被拦时设 `$env:HS_MIRROR='https://gh-proxy.com/' 重跑）" }
}
$ManifestMap = @{}
Get-Content $Manifest | ForEach-Object {
    $p = $_ -split '\s+'
    if ($p.Count -ge 3) { $ManifestMap[$p[2]] = @{ sha = $p[0]; size = [int64]$p[1] } }
}

function Test-Sha($path, $name) {
    if (-not $ManifestMap.ContainsKey($name)) { return $true }   # 清单未收录则跳过
    ((Get-FileHash $path -Algorithm SHA256).Hash.ToLower()) -eq $ManifestMap[$name].sha
}

# ---------- 下载（下到 .download 临时文件→校验→转正；不用 -C - 续传——302 重定向下不可靠） ----------
function Get-Tar($f, $base = $BaseUrl) {
    $dst = Join-Path "$Dir\dist" $f
    if ((Test-Path $dst) -and (Test-Sha $dst $f)) { Log "跳过（sha256 匹配）: $f"; return }
    Log "下载 $f"
    $part = "$dst.download"
    if (Test-Path $part) { Remove-Item $part -Force }
    if ($Token) {
        $aid = Get-AssetId $f
        if (-not $aid) { Die "release 里没有资产: $f" }
        curl.exe --connect-timeout 15 -fSL --retry 3 -H "Authorization: Bearer $Token" -H "Accept: application/octet-stream" -o $part "$Api/releases/assets/$aid"
    } else {
        curl.exe --connect-timeout 15 -fSL --retry 3 -o $part (Mirror-Url "$base/$f")
    }
    if ($LASTEXITCODE -ne 0) { Die "下载失败: $f（GitHub 被拦时设 `$env:HS_MIRROR='https://gh-proxy.com/' 重跑；私有库需 HS_GITHUB_TOKEN）" }
    if (Test-Sha $part $f) {
        Move-Item $part $dst -Force
    } else {
        Remove-Item $part -Force; Die "sha256 校验失败: $f（已删除，重跑会重下）"
    }
}

foreach ($c in @("console","router","hse","agent")) { Get-Tar "$c-$arch.tar" }
$other = if ($arch -eq "x86_64") { "aarch64" } else { "x86_64" }
Get-Tar "agent-$other.tar"   # 另一架构 agent 入镜像库（推异构节点用）

if ($WithImage) {
    # image-server 超 GitHub 单资产 2GB 上限 → 分卷发布；Gitee 附件限 100MB 放不下分卷。
    # gitee 源时：清单里没有分卷条目，且直连 GitHub 常被掐——自动走 gh-proxy.com 镜像前缀。
    $ImgBase = $BaseUrl
    if ($Source -eq "gitee") {
        $ImgBase = "https://gh-proxy.com/https://github.com/$GhRepo/releases/download/$Version"
        Warn "图像服务镜像仅发布在 GitHub（Gitee 附件限 100MB）——该部分自动走 gh-proxy.com 镜像"
    }
    foreach ($a in @("x86_64","aarch64")) {
        $t = "image-server-$a.tar"
        # 分卷判定：优先本地 manifest（GitHub 源清单含 part 条目）
        $parts = @($ManifestMap.Keys | Where-Object { $_ -like "$t.part-*" } | Sort-Object)
        if ($parts.Count -eq 0) {
            # 清单无分卷（gitee 清单不含）→ 逐个 HEAD 探测 part-aa..ah
            $probe = @()
            foreach ($s in @("aa","ab","ac","ad","ae","af","ag","ah")) {
                curl.exe -fsIL --connect-timeout 15 -o NUL (Mirror-Url "$ImgBase/$t.part-$s") 2>$null
                if ($LASTEXITCODE -eq 0) { $probe += "$t.part-$s" } else { break }
            }
            $parts = $probe
        }
        if ($parts.Count -gt 0) {
            Log "下载 $t（$($parts.Count) 个分卷）"
            foreach ($p in $parts) { Get-Tar $p $ImgBase }
            Log "拼装 $t"
            $out = [System.IO.File]::Create((Join-Path "$Dir\dist" $t))
            try { foreach ($s in $parts) { $b = [System.IO.File]::OpenRead((Join-Path "$Dir\dist" $s)); try { $b.CopyTo($out) } finally { $b.Close() } } }
            finally { $out.Close() }
            if (-not (Test-Sha (Join-Path "$Dir\dist" $t) $t)) {
                Remove-Item (Join-Path "$Dir\dist" $t) -Force; Die "$t 拼装后 sha256 不符（已删除，重跑重下）"
            }
            Log "$t 拼装校验通过"
        } else { Get-Tar $t $ImgBase }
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
  -e "LAN_IP=$LanIp" `
  -v "$DDir/data/console:/data" -v "$DDir/dist:/dist" `
  -v "//var/run/docker.sock:/var/run/docker.sock" `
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
Log "[6/6] 健康验收通过"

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

# 博菡衡枢 HENGSHU 用户指南

© 苏州市博菡信息科技有限公司

> **文档版本 v1.3.0 ｜ 对应平台版本 v1.3.0**
> 版本同步规则：平台每次迭代更新（git tag），本文档同步更新并重标版本号；文内截图与所述功能以同版本平台为准。

衡枢 HENGSHU 是多机推理 API 负载均衡平台：**一个统一 OpenAI 兼容入口**（`VIP:9000`），把多张显卡/多台推理机（x86 + NVIDIA PCIe 卡、Jetson、DGX Spark 等 ARM64）纳管成一个集群，提供智能路由、模型分发、监控仪表盘、Web 终端、多租户与气隙离线交付能力。

**Slogan：万流归一，衡以分之。**

---

## 目录

1. [平台架构与组件](#1-平台架构与组件)
2. [快速开始](#2-快速开始)
3. [登录](#3-登录)
4. [驾驶舱（概览）](#4-驾驶舱概览)
5. [节点管理](#5-节点管理)
6. [模型服务（启动/分发/巡检）](#6-模型服务)
7. [Web 终端](#7-web-终端)
8. [统一 API 入口（Router）](#8-统一-api-入口router)
9. [HSE 智能路由引擎](#9-hse-智能路由引擎)
10. [多租户](#10-多租户)
11. [授权体系（License）](#11-授权体系license)
12. [语义引擎部署（Ollama）](#12-语义引擎部署ollama)
13. [审计](#13-审计)
14. [系统设置](#14-系统设置)
15. [运维与排障](#15-运维与排障)
16. [生产强化（T1-T5）](#16-生产强化t1-t5v120-之后引入)
17. [AutoOps 自治运维](#17-autoops-自治运维)

---

## 1. 平台架构与组件

```
                ┌────────────────────────────────────────────┐
   客户端 ────► │ Router  :9000（统一入口，OpenAI 兼容）      │
                │   ├─ /v1/chat/completions（对话）           │
                │   ├─ /v1/images/generations（图像）         │
                │   ├─ 会话保持 / 失败迁移 / 重试             │
                │   └─ 调用 HSE 决策（失联自动降级负载均衡）   │
                ├────────────────────────────────────────────┤
                │ HSE 路由引擎 :9100（授权能力位驱动）         │
                │   信号层→投影→决策（规则/语义/裁判/亲和）    │
                ├────────────────────────────────────────────┤
                │ Console 控制台 :8080（本指南的主体）         │
                │   管理面 UI + REST API + Web 终端 + 审计     │
                ├────────────────────────────────────────────┤
                │ Redis（注册表/规则/租户/事件流/计量）        │
                └────────────────────────────────────────────┘
                          │ SSH 纳管 / Agent 心跳
        ┌─────────────────┼──────────────────┐
        ▼                 ▼                  ▼
   ┌─────────┐      ┌─────────┐        ┌─────────┐
   │ X86 节点 │      │ Spark   │        │ Jetson  │  …
   │ L4/5090 │      │ GB10    │        │ Orin    │
   │ Agent:9100     │ Agent   │        │ Agent   │
   └─────────┘      └─────────┘        └─────────┘
```

| 组件 | 默认端口 | 职责 | 交付形态 |
|---|---|---|---|
| Console | 8080 | 管理控制台（本 UI）+ 纳管/分发/审计 | docker tar（amd64/arm64） |
| Router | 9000 | 统一 API 入口、负载均衡、会话保持 | docker tar |
| HSE | 9100 | 智能路由引擎（授权分级 STD/PRO/ENT） | docker tar |
| Agent | 9100（节点侧） | 节点心跳、服务启停、指标采集、终端 | docker tar（随节点架构） |
| Redis | 6379 | 状态中枢 | 复用现有或随包 |

**重点**：Console 无状态，可部署到任意节点（包括被纳管的推理机本机）；所有状态在 Redis。

---

## 2. 快速开始

**目标：10 分钟跑通「纳管一台推理机 → 起一个模型 → 统一入口发问」。**

### 2.0 一键安装（推荐）

#### 2.0.0 桌面 APP（图形化安装，推荐给普通用户）

下载对应平台安装包（**仅约 8MB**，平台镜像在安装过程中按需拉取）：

| 平台 | 安装包 | 安装方式 |
|---|---|---|
| Windows 10/11 x64 | `衡枢HENGSHU_1.3.0_x64-setup.exe` | 双击 → 下一步到底 |
| Linux x86_64（Debian/Ubuntu） | `hengshu-desktop_1.3.0_amd64.deb` | `sudo apt install ./hengshu-desktop_1.3.0_amd64.deb` |
| Linux aarch64（DGX Spark 等） | `hengshu-desktop_1.3.0_arm64.deb` / `.AppImage` | deb 同上；AppImage `chmod +x` 后直接运行 |

安装后桌面出现「衡枢 HENGSHU」图标。打开后：

1. **环境检测**：自动检测 Docker（Windows 需先装好 Docker Desktop 并启动）；
2. **安装配置**：安装目录、下载源（国内选 Gitee，约 2MB/s）、是否附带图像服务镜像（13GB，可后补）；
3. **安装执行**：日志全程滚动可视，失败可一键重试（幂等，已下好的包不会重下）；
4. **完成**：一键打开控制台（内嵌浏览器）。

此后日常双击桌面图标即启动器：显示四服务运行状态、一键启停、一键进控制台。

> 自行构建安装包：Windows 在仓库根 `cd desktop && npm run tauri build`；Linux 在目标架构机器上 `bash desktop/build-linux.sh`（自动装依赖，产出 deb+AppImage）。

#### 2.0.1 命令行一键脚本（服务器/极客）

**Linux**（x86_64 / aarch64 自动探测）：

```bash
curl -fsSL https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.sh | bash
```

**国内网络推荐走 Gitee 镜像**（实测 ~2MB/s vs GitHub ~50KB/s）：

```bash
curl -fsSL https://gitee.com/xbohan/hengshu-platfrom/raw/main/scripts/install.sh | HS_SOURCE=gitee bash
```

**Windows**（PowerShell，需 Docker Desktop）：

```powershell
irm https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.ps1 | iex
```

安装器行为：从 GitHub Release 拉取本架构交付 tar（console/router/hse + agent 双架构；**sha256 逐包校验**，断点续传，重跑幂等跳过）→ docker load → 启动 redis（AOF 持久化）+ console + router + hse → 健康验收。**零提问**：admin 密码 / Router API Key / SECRET_KEY / HENGSHU_CRED_KEY 全部自动生成，打印一次并落盘 `<安装目录>/.env`（仅属主可读，立即备份）。装完打开 `http://<IP>:8080` 登录，License 激活、节点纳管、路由规则、语义引擎、模型库等全部在网页自主配置。

| 选项 | 说明 |
|---|---|
| `--dir PATH` | 安装目录（默认 `~/hengshu` / `~\hengshu`） |
| `--with-image-server` | 同时拉取图像服务镜像 tar（约 13GB，跑图像生成才需要） |
| `--image-server-only` | 已装平台，事后补拉图像包进镜像库 |
| 环境变量 | `HS_ADMIN_PASSWORD`（指定密码）/ `HS_LAN_IP` / `HS_VERSION` / `HS_MIRROR`（GitHub 镜像站前缀，如 `https://gh-proxy.com/`，资产 CDN 被拦时用）/ `REDIS_IMAGE` |

> **GitHub 资产 CDN 被拦**（curl 错误 28 / SSL connection timeout，卡在 manifest 下载）时，整条命令换镜像站拉取：`curl -fsSL https://gh-proxy.com/https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.sh | HS_MIRROR=https://gh-proxy.com/ bash`

**气隙/无外网环境**：把 `dist/` 整个目录拷到目标机，跳过下载步骤手动执行 §2.1 的 docker load + run。

### 2.0.2 部署前置条件检查清单

逐项确认，全部打勾再开始：

| 检查项 | 要求 | 确认方法 |
|---|---|---|
| 控制台主机 OS | Windows 10+/Linux（docker 可用） | `docker version` 能跑 |
| Docker | 20.10+，buildx 可用（离线装载用） | `docker buildx version` |
| 推理节点 | Linux（x86_64 或 aarch64），docker 可用，SSH 可达 | `ssh user@node "docker version"` |
| 节点 GPU 驱动 | NVIDIA 驱动 + nvidia-container-toolkit（vllm 容器需要） | 节点上 `docker run --rm --gpus all nvidia/cuda:12.0.0-base nvidia-smi` |
| 网络 | 控制台↔节点互通；节点↔Redis 互通；**集群内网不走系统代理** | 互 ping + `curl --noproxy '*'` 验证 |
| 端口 | 8080(console)/9000(router)/9100(hse、节点 agent)/6379(redis) 未被占用 | `netstat -ano \| findstr 端口号`（Win）/ `ss -tlnp`（Linux） |
| 磁盘 | 控制台 ≥5GB（tar+录屏）；节点按模型大小（27B 模型 ≈60GB） | `df -h` |
| Redis | 7.x，无密码或内网信任域 | `redis-cli ping` → PONG |
| 模型来源 | 在线（HF/ModelScope 镜像可达）或气隙（模型文件已拷入节点模型目录） | — |

**目录约定（重要）**：每个节点一个统一的**模型根目录**（如 `/home/user/models`），模型以子目录形式存放（`/home/user/models/Qwen3-8B/`）。平台的模型分发、挂载、完整性校验全部围绕这个约定。

### 2.1 启动平台三件套

**环境变量全表**（生产部署逐项过）：

| 组件 | 变量 | 必填 | 说明 |
|---|---|---|---|
| Console | `REDIS_URL` | ✓ | Redis 内网地址 |
| Console | `REDIS_ADVERTISE` | ✓ | 节点回连用的 Redis 地址（控制台多网卡时填节点可达的那个） |
| Console | `ADMIN_PASSWORD_HASH` | ✓ | 管理员密码 bcrypt 哈希（生成命令见下） |
| Console | `SECRET_KEY` | ✓ 生产 | JWT 签名密钥（开发默认值仅限试用） |
| Console | `MASTER_KEY` | ✓ 生产 | 凭证加密主密钥（节点 SSH 凭证 AES-GCM） |
| Console | `INSTALL_TAR_DIR` | 气隙必填 | agent tar 所在目录（容器内路径） |
| Console | `TERM_RECORD_DIR` | 建议 | 终端录屏存储目录（挂卷持久化） |
| Console | `TOKEN_TTL` | 否 | 登录态秒数（默认 43200） |
| Router | `REDIS_URL` | ✓ | 同上 |
| Router | `ROUTER_API_KEY` | ✓ 生产 | 管理员 API Key（调 Router 的最高权 key） |
| Router | `HSE_URL` | 建议 | 引擎地址；不配则纯负载均衡 |
| HSE | `REDIS_URL` | ✓ | 同上 |
| Agent（平台自动配） | `NODE_ID` / `REDIS_URL` | 自动 | 纳管时由安装链路注入，无需手工 |

```bash
# Redis（任一可达地址，生产建议独立部署；--appendonly 落盘持久化，重启不清零）
docker run -d --name hengshu-redis -p 6379:6379 \
  -v ./data/redis:/data --restart unless-stopped \
  redis:7 --appendonly yes --appendfsync everysec

# Console（管理面）
docker load < console-x86_64.tar        # arm64 机器用 aarch64 包
docker run -d --name hengshu-console -p 8080:8080 \
  -e REDIS_URL=redis://<redis地址>:6379/0 \
  -e REDIS_ADVERTISE=redis://<控制台对外IP>:6379/0 \
  -e ADMIN_PASSWORD_HASH=$(python3 -c "import bcrypt;print(bcrypt.hashpw(b'你的密码',bcrypt.gensalt()).decode())") \
  -e INSTALL_TAR_DIR=/dist -v ./dist:/dist \
  hengshu/console:latest

# Router（流量面）
docker load < router-x86_64.tar
docker run -d --name hengshu-router -p 9000:9000 \
  -e REDIS_URL=redis://<redis地址>:6379/0 \
  -e HSE_URL=http://<hse地址>:9100 \
  hengshu/router:latest

# HSE 引擎
docker load < hse-x86_64.tar
docker run -d --name hengshu-hse -p 9100:9100 \
  -e REDIS_URL=redis://<redis地址>:6379/0 \
  hengshu/hse:latest
```

### 2.2 纳管第一个节点

1. 浏览器打开 `http://<控制台IP>:8080`，登录（默认 admin）
2. 「节点管理」→「添加节点」：填 SSH 地址/端口/用户/密码或私钥 → 平台自动推送安装 Agent（气隙环境预置 `INSTALL_TAR_DIR` 的 agent tar）
3. 节点上线（卡片显示 online、GPU 型号、显存）

### 2.3 起第一个模型

「节点管理」→「启动模型」对话框：
- 勾选目标节点
- 服务/模型名：`Qwen3-8B`
- 启动命令：`vllm serve /models/Qwen3-8B --port {port} --served-model-name Qwen3-8B`
- 服务端口：`8100`
- 卷挂载：`/home/user/models:/models:ro`（宿主机模型目录）
- 点「启动」→ 模型本地缺失时**自动从内网他机拷贝或在线拉取**（事件流可见进度）

### 2.4 发第一个请求

```bash
curl http://<控制台IP>:9000/v1/chat/completions \
  -H "Authorization: Bearer <管理员Key或租户Key>" \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","messages":[{"role":"user","content":"你好"}]}'
```

响应中的 `instance` 字段告诉你请求实际落在哪个节点。

### 2.5 首次部署验证清单

逐项过，全绿才算部署完成：

| # | 验证 | 命令/路径 | 期望 |
|---|---|---|---|
| 1 | Console 存活 | `curl http://<IP>:8080/api/healthz` | `{"ok":true,"version":"1.0.0"}` |
| 2 | Router 存活 | `curl http://<IP>:9000/healthz` | `{"ok":true,"version":"1.0.0"}` |
| 3 | HSE 存活 | `curl http://<IP>:9100/healthz` | `ok:true`，`license_ok` 视授权态 |
| 4 | 登录 | UI 登录 admin | 进驾驶舱无红色错误条 |
| 5 | 节点上线 | 节点管理页 | 卡片 online、GPU 信息正确 |
| 6 | 服务启动 | 启动模型 → 事件流 | `svc ▸ ... 启动完成` |
| 7 | 路由转发 | 发一条 chat 请求 | 200 + `instance` 落点字段 |
| 8 | HSE 决策 | 建一条关键字规则再发请求 | 审计页回放出现命中记录 |
| 9 | 授权 | 系统设置 → 授权 | 已激活 + 版本/能力位正确 |
| 10 | 终端 | Web 终端连节点执行 `hostname` | 回显正确；`reboot` 被拦截 |

---

## 3. 登录

![登录页](assets/01-login.png)

- 默认管理员 `admin`，密码由部署时 `ADMIN_PASSWORD_HASH` 环境变量设定
- 登录态有效期默认 12 小时（`TOKEN_TTL`）
- 角色三档：**viewer**（只读）/ **operator**（运维：节点/服务/规则/租户写操作）/ **admin**（全部 + 用户管理 + 授权）

**重点**：连续输错密码有审计记录（审计页可见）；忘记密码只能由部署者重设 `ADMIN_PASSWORD_HASH` 重启 Console。

---

## 4. 驾驶舱（概览）

![驾驶舱](assets/02-dashboard.png)

进入即见的集群总览，数据每 4 秒自动刷新（系统设置可改间隔）。

**KPI 行（五卡）**：
| 卡片 | 含义 |
|---|---|
| 集群实时 QPS | Router 当前每秒请求数 |
| 在线会话 | 粘性会话绑定数（会话保持中） |
| 集群吞吐 | 全集群 tokens/s 合计 + 运行中服务数 |
| 平均 TTFT | 首 token 延迟均值（<500ms 为优良） |
| 在线节点 | online/总数，离线时红色告警 |

**图区**：
- 第一行：QPS 趋势曲线（实时）＋ 集群水位（GPU 利用率/显存占比，按节点加权）＋ **集群事件流（占两列宽）**
- 第二行（四等列）：TTFT 延迟 ｜ **模型用量排行**（三层重叠：蓝=累计总 tokens / 橙=24h 累计 / 绿=当前每秒 tok/s，log 轴；0 值不画条）｜ **会话分布**（按真实落点模型聚合，auto 接入也显示具体模型）｜ **租户分布**（按租户 tokens_total 环形占比，tooltip 带 in/out 拆分；零用量租户不占扇区只计数）
- 节点健康矩阵
- HSE 路由决策面板（replay 聚合：决策总数/规则命中率/影子命中——影子命中为 0 时不显示该格）

**事件流**：集群发生的一切——节点上下线、服务启停、模型分发进度、崩溃告警、授权事件、**路由回退**（引擎决策的模型无在线实例时 WARN 留痕，点名决策目标与实际回退）。级别：INFO / OK / WARN / ERR。

**授权异常横幅**：License 未激活/异常/宽限期时出现在 KPI 行下方（不挡数据）。点按指引到「系统设置 → 授权」处理。

**重点操作**：
- 右上角「⏸ 暂停实时流」可冻结刷新（查历史数字时用）
- 铃铛图标查看未确认告警

---

## 5. 节点管理

![节点管理](assets/03-nodes.png)

每节点一卡：状态（online/offline）、主机名、IP、架构（x86_64/aarch64）、GPU 型号、显存/温度/功耗实时值、已跑服务列表。

### 5.1 纳管新节点

「添加节点」：填 SSH 主机/端口/用户名 + 密码**或**私钥（PEM 全文粘贴）。平台自动：
1. 探测架构（amd64/arm64）选对应 agent tar
2. SFTP 推送 → docker load → 起 Agent 容器
3. TOFU 指纹登记（首次信任，变更会告警）
4. 心跳上线
5. **自动预置平台自研镜像**（镜像库中 `hengshu/*` 的 image-server 等，按节点架构选 tar）——新节点上线即可启动图像生成等框架服务，无需手工 docker load

**气隙环境**：把 `dist/agent-x86_64.tar` / `agent-aarch64.tar` 放到 Console 的 `INSTALL_TAR_DIR`，安装走离线装载，无需外网。

**重点**：SSH 凭证加密存储（AES-GCM，主密钥来自 `MASTER_KEY` 环境变量），仅用于安装/重装；日常心跳走 Agent HTTP。

### 5.2 改连接 / 重装

节点卡片「改连接」：更新 SSH 地址或凭证（重装 Agent 时用）。「重装」会推送当前 `INSTALL_TAR_DIR` 里的 tar 升级 Agent——**平台升级后务必对所有节点执行一次重装**，让新能力（如服务类型上报）生效。

### 5.3 网络设置与网卡

展开节点卡片可见网卡清单（含 down/无 IP/虚拟接口标记）。多机并行（TP）部署时需为每台节点选择**同二层链路的互联网卡**（NCCL/Ray 走该网段）。

### 5.4 NCCL 多机链路测试

「节点管理」勾选 ≥2 台在线节点 → 「NCCL环境」区，三步法定位多机互联问题（RoCE/以太网）：

1. **① ping 验证**：所选网卡两两互 ping，先确认二层/三层可达
2. **② 免密互通**：节点间 SSH 免密检查（mpirun 类编排的前置）
3. **③ NCCL all_reduce**：真实 NCCL 压测并回报带宽

**两种执行模式**：

| 模式 | 触发 | 行为 |
|---|---|---|
| **默认（逐节点）** | 运行命令留空 | 每节点各起一个 rank 跑 `torchrun` all_reduce，逐节点回报成败与日志 |
| **单点编排** | 填写自定义命令 | **只在 master（首个勾选节点）执行**，由命令自行跨机编排（如 `mpirun -np N -H host1,host2 -x NCCL_IB_HCA ...`）；其余节点标记「由 master 编排」 |

**附加环境变量**：多行文本框，空格分隔 `KEY=VALUE`（RoCE 调参如 `NCCL_IB_HCA=mlx5_0 NCCL_IB_GID_INDEX=3`；P2P 机型的 `NCCL_P2P_*` 也在此自行添加——平台不硬编码，按机型自己定）。

**「NCCL环境」按钮** = 测试镜像就位 + 容器内 torch/NCCL 自检（独立于测试执行的环境准备）。结果区显示 master 汇总带宽（`Avg bus bandwidth`）与每节点状态/日志。

### 5.5 删除节点

删除即解除纳管（Agent 停止移除）；节点上的服务容器一并停止登记。**墓碑机制**：刚删除的节点短暂留痕，防止幽灵 Agent 重新注册。

---

## 6. 模型服务

![启动模型对话框](assets/09-launch-dialog.png)

「节点管理」→「启动模型」对话框是部署入口（对话框高度自适应，内容超出时内部滚动）。

### 6.1 启动参数逐项

| 字段 | 说明 | 示例 |
|---|---|---|
| 节点勾选 | 单选=单节点；勾 ≥2 台=多机 TP 并行 | S2 + S3 |
| 服务/模型名 | 服务标识，也是路由模型名 | `Qwen3-8B` |
| 镜像 | 推理容器镜像——**本地缺失时：先尝试节点在线拉取，失败则自动从控制台「服务镜像库」分发离线 tar 装载后重试启动** | `hengshu/image-server:latest-arm64` |
| 启动命令 | 容器内执行；`{port}` 占位符自动替换 | `vllm serve /models/Qwen3-8B --port {port} --served-model-name Qwen3-8B` |
| 服务端口 | 容器监听端口 | `8100` |
| **服务类型** | **chat / embedding / image / custom**（见 6.3） | chat |
| 路由档位 | 仅 chat 类型可选：fast/medium/strong（HSE 档位路由用） | strong |
| 健康探测路径 | 仅 custom 类型显示 | `/system_stats` |
| 环境变量 | 每行 `KEY=VALUE` | `HF_HUB_OFFLINE=1` |
| 卷挂载 | 每行 `宿主路径:容器路径[:ro]`，**模型权重必配** | `/home/user/models:/models:ro` |

### 6.2 模型自动分发

启动命令里出现 `/models/<目录名>` 时，平台自动：
1. **本机已有且完整**（含 `config.json`/`params.json`/`model_index.json` 或权重文件）→ 直接启动
2. **他机有** → 内网 tar 流拷贝（控制台中转，事件流显示进度）；先落 `<模型>.hs-part` 临时目录，成功后才转正，**半成品永远不会被当成已有模型**
3. **全网无** → 节点在线拉取（ModelScope/HF 镜像，大模型需数十分钟）
4. **目录在但不完整** → WARN 事件明示并重新拉取补齐

**重点**：vllm 只支持 LLM/embedding 模型；图像/多模态生成模型请用对应框架（见 6.3 服务类型）。

### 6.3 服务类型（kind）

| 类型 | 路由行为 | 适用 |
|---|---|---|
| **LLM 对话**（默认） | 进对话路由池，`/v1/chat/completions` | Qwen/Llama 等生成模型（vllm/llama.cpp） |
| **Embedding** | 进路由池，`/v1/embeddings` | bge-m3 等向量模型 |
| **图像生成** | 独立图像池，`/v1/images/generations` | Qwen-Image/SD（预置镜像 `hengshu/image-server`，环境已固化） |
| **自定义框架** | **不进路由池**，仅纳管监控/启停/日志 | 任意自研 serving；流量直连节点端口 |

**图像生成预置镜像**：`image-server-<arch>.tar`（diffusers 环境预装），启动命令只需一行
`python /opt/hs-extra/server.py --model /models/<模型目录> --port {port}`——依赖不写在启动命令里
（气隙环境无法 pip，且每次启动重复装依赖易失败）。详见 `extras/image_server/README.md`。

### 6.4 多机并行（Ray 集群，v1.1.0 完善）

![多机并行策略](assets/12-launch-multinode.png)

单机装不下的大模型可横跨多节点部署（一个模型 = 一个推理实例，对外仍是统一 API）。

**操作**：启动对话框勾选 ≥2 台在线节点 → 出现「多机并行策略」区与每节点网卡选择：

- **流水线并行 PP×N（推荐）**：层间切分（TP=每节点卡数 × PP=节点数），节点间只传激活值——无 NVLink 的以太网/RoCE 互联场景通信量最小，vllm 官方对 L40S 类无 NVLink 设备的推荐姿势
- **张量并行 TP×N**：层内切分（TP=集群总卡数），节点间高频交换中间张量——仅在高速互联（RoCE/IB 实测达标）时选
- **NCCL 互通自检**（勾选）：启动前先跑 all_reduce 测试，不过则不进入启动流程（避免半个钟头模型加载完才发现链路不通）
- **master = 勾选列表首个节点**（API 入口所在）；事件流明示所选策略与 world size

**硬约束**（平台自动校验，不满足直接中止并报原因）：
- 各节点 GPU 卡数一致（agent 心跳上报 `gpu_count`/`gpu_name`）
- 每节点选好互联网卡且 IP 可达
- 模型经分发链路确保各节点同名目录（自动）

**编排流程**（受理制，事件流全程可见）：模型分发 → Ray head（master）→ worker 并行加入 → 集齐 world 节点 → master 起 `vllm serve --tensor-parallel-size=<每机卡数> --pipeline-parallel-size=<节点数> --distributed-executor-backend ray` → 注册实例进路由池。删除服务时自动连带清理各节点 Ray 容器。

> 多机并行只改变推理实例的内部拓扑——路由/规则/会话保持/授权对多机实例与单机实例一视同仁。

### 6.5 服务巡检、自动恢复与崩溃循环

Agent 每 5 秒巡检：
- 状态三态：`running` / `stopped` / `crashing`（重启 ≥3 次判崩溃循环）
- **自动恢复**（v1.2.0）：容器被**外部**停止（如他人 SSH 上来 docker stop）→ 下一巡检周期自动 `docker start` 拉起，事件流 WARN 提示「检测到外部停止，已自动恢复」；平台手动「停止」/「删除」有标记区分，**不会**被误拉；崩溃循环不拉（故障不反复）；同实例 5 分钟冷却防拉扯
- **野容器自动纳管**：`hs-svc-*` 容器在运行但 Agent 登记缺失（登记丢失/Agent 换过/容器被外部重启）→ 每 ~60 秒自动从容器配置恢复 spec（镜像/启动命令/端口，框架与服务类型按命令推断）重新登记，实例指标与路由随之恢复；事件流 WARN 留痕「容器在运行但平台未登记——已自动纳管」
- 转为 crashing 时**自动抓容器日志尾部打进节点系统日志**（事件流可见）
- 启动后 15s/2min 两次巡检，没活即报日志

### 6.6 服务操作

节点卡片服务行：停止 / 重启（沿用持久化 spec）/ 删除（保留 spec 作为下次启动模板）/ 查看日志。

---

## 7. Web 终端

![Web 终端](assets/10-terminal-live.png)

浏览器内直连节点 Shell（SSH over WebSocket），仅 **admin** 可用。

- **多终端**：默认 1 个；「+」添加，2 个并排、3 个品字形、最多 4 个同屏同时连接
- **会话保持**：除非主动点「断开」，浏览其他页面连接不断（回来即恢复原会话）
- **命令审计与管控**：全命令落审计；黑白名单机制——`reboot`/`rm -rf /` 等高危命令直接拦截（事件流 WARN）
- **录屏**：asciinema 格式全程录制，审计页可下载回放（.cast）
- **连接自愈**：字体加载竞态自动处理，异常时「诊断」按钮一键上报渲染状态到服务端事件流

---

## 8. 统一 API 入口（Router）

所有流量走 `http://<平台IP>:9000`，OpenAI 兼容。

### 8.1 端点一览

| 端点 | 说明 |
|---|---|
| `POST /v1/chat/completions` | 对话（流式/非流式） |
| `GET /v1/models` | 在线模型清单 |
| `POST /v1/images/generations` | 图像生成（直通 image 类型服务） |
| `GET /healthz` | 存活探针（含版本号） |

### 8.2 认证

`Authorization: Bearer <key>`：
- **管理员 Key**：部署时 `ROUTER_API_KEY` 环境变量（无限额）
- **租户 Key**：多租户页签发（`hs-tnt-...`，QPS 限流 + 用量计量 + 模型白名单）

### 8.3 模型选择模式

```jsonc
{"model": "auto"}            // 全自动：HSE 规则/智能路由决策，未命中按负载挑
{"model": "Qwen3-8B"}        // 指定模型（该模型多实例间负载均衡）
```

`auto`（或 `*`、留空）三者为同义「不指定」：对话走规则/负载；**图像生成（PRO/ENT）走全部图像实例负载均衡**——客户端无需关心后端有几台生图节点。

### 8.4 会话保持（粘性）

- 请求头 `X-Session-Id: <id>` 或 body `session_id`：同会话请求**绑定到同一实例**（上下文 KV 连续）
- 实例宕机自动迁移：历史消息自动重放给新实例，客户端无感
- 响应带 `session_id`（新建时）与 `instance`（落点）

### 8.5 规则路由（类型直达）

请求头 `X-Type: code` 或 body `"type": "code"` 命中「路由规则」页的类型映射表，直接改写目标模型（优先级高于 HSE）。

### 8.6 失败重试与超时

- 上游连接失败/裸网络异常/5xx：自动换实例重试（最多 3 次），事件流 WARN 记录迁移
- **上游 4xx（客户端错误）原样透传**：上下文超长、参数非法这类问题是请求本身的问题，不是实例故障——Router 不重试、不 502，把上游状态码与错误体原样返回（如 vllm 的 `maximum context length is N tokens`），客户端能直接看到真因并修正请求
- 上游超时默认 1800s（长推理任务友好）
- 全程流式计量：token 用量按租户累计

**示例**（流式）：
```bash
curl -N http://<平台IP>:9000/v1/chat/completions \
  -H "Authorization: Bearer ***" \
  -H "X-Session-Id: demo-001" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"写个快排"}]}'
```

### 8.7 图像生成与 chat→image 桥接（PRO/ENT）

**直调图像端点**（OpenAI 标准）：

```bash
curl http://<平台IP>:9000/v1/images/generations \
  -H "Authorization: Bearer ***" \
  -d '{"model":"auto","prompt":"一只橘猫坐在键盘上，扁平插画","size":"1024x1024"}'
```

**chat→image 桥接**：对话端点里按规则触发出图——规则（如关键字「生图/生成一张图片」）把 chat 请求路由到图像模型时，平台自动提取最后一条用户消息作提示词出图，以标准 chat completion 返回 markdown 内联图（`![...](data:image/png;base64,...)`），支持 markdown 渲染的前端（如 workbuddy）直接显示图片：

```bash
curl http://<平台IP>:9000/v1/chat/completions \
  -H "Authorization: Bearer ***" \
  -d '{"model":"auto","messages":[{"role":"user","content":"生成一张图片：一只橘猫坐在键盘上"}]}'
# → 200，choices[0].message.content 为内联图 markdown，instance 字段显示实际出图节点
```

- 图像路由为 **PRO/ENT 能力**：STD 档位下上述两端点均返回 403（明确提示升级，不静默降级）
- **图像池空不回退**：规则命中图像模型但无在线图像实例时，明确 503「稍后重试」——**绝不回退到文本模型**（文本模型会模仿桥接格式伪造「已生成图片+假直链」）
- **注入标记自动清洗**：外部平台（如 WorkBuddy）会在 user 消息里注入上下文标记（`<system-reminder>`/`<craft_mode>`/`<user-query>` 等）——桥接提取生图提示词时自动剥除（垃圾块整剥、包裹标签只剥标记留内容），不污染出图、不破坏回复的 markdown 图片语法；图片端点带 `Access-Control-Allow-Origin: *`，外部前端 webview 可跨域加载内联图
- 租户白名单对图像模型同样生效（ENT）
- **流式前端兼容**：`stream: true` 时返回标准 SSE；出图等待期（1024×1024 约 1~2 分钟）每 15 秒发 keepalive 心跳保活——流式聊天前端（如 workbuddy）不会因空闲超时中断；完成后单 chunk 发全量内联图 + `stop` + `[DONE]`

---

## 9. HSE 智能路由引擎

![路由规则](assets/05-rules.png)

HSE（HengShu Engine）是独立进程（:9100）的可插拔智能路由引擎，Router 内部调用 `/v1/route-decision` 取决策；**引擎失联自动降级回普通负载均衡（fail-open），流量永不因引擎故障中断**。

### 9.1 规则结构

每条规则 = **条件（when）+ 动作（action）+ 优先级 + 开关 + 影子**：

- **动作**：目标模型（下拉选在线模型）或**档位别名**（fast/medium/strong——按启动服务时打的档标签路由，档内负载均衡；档位无在线实例自动回退全池）
- **优先级**：数字大者先匹配；同优先级比置信度，再同比**成本权重**（小者优先——「模型参数」区设置）
- **影子模式**（👻）：命中只记录不执行——新规则先挂影子观察一周再启用（审计页回放可见）

### 9.2 条件信号（按授权版本可用性）

| 条件 | 版本 | 说明 |
|---|---|---|
| 关键字 | STD | 逗号分隔；可选作用域（最后一条用户消息/全部消息/系统提示） |
| 上下文长度 | STD | ctx_min/ctx_max（token 数区间） |
| 结构特征 | STD | 含代码块 / 语言（中文/英文） |
| **语义例句** | PRO | 每行一条例句（3-5 条最佳）；提问与例句语义相近（bge-m3 向量 + 稀疏重合混合打分）超过阈值即命中；阈值留空走 模型阈值→默认 0.62 |
| **裁判** | ENT | 小 LLM 对请求做 YES/NO 终裁（裁判问题可自定义）；裁判答 YES 才命中 |

**条件组合逻辑**（v1.1.0+）：规则多条件默认「全部命中」（AND，严格）；可切「**任一命中**」（OR，灵活——如生图规则「关键词或语义任一命中即路由」，说法怎么变都能理解）。规则表单「任一命中/全部命中」选择器；规则行显示「任一命中」标记。

**α 激进度**（系统设置，PRO）：全局滑块，越高语义路由阈值越宽松（±0.1 偏移）。

#### 三档路由策略总览

引擎 License 决定客户能用哪种路由手段；平台底座（负载均衡、故障回退、会话保持、fail-open）三档全有。

| 能力 | STD | PRO | ENT |
|---|:---:|:---:|:---:|
| 关键字/上下文/结构信号、优先级、成本决胜、档位别名 | ✓ | ✓ | ✓ |
| 语义例句路由、决策回放、α 激进度 | — | ✓ | ✓ |
| **图像生成路由**（/v1/images/* + chat→image 桥接） | — | ✓ | ✓ |
| 裁判、前缀亲和、自学习统计、租户隔离 | — | — | ✓ |

#### 三档定位（一句话版）

> **STD（负载均衡版）**：多节点统一入口，按节点负载自动分发会话；带基础规则路由，适合**同构模型池**（多机跑同一模型扛并发）或**分流规则明确**的场景（关键词/长度规则写得清）。
> **PRO（语义路由版）**：不同节点部署不同能力的模型（代码/对话/长文/图像），引擎用语义理解自动判断每次请求该去哪；路由决策全程可回放审计。
> **ENT（企业版）**：对外卖 API 的运营形态——裁判仲裁、会话前缀亲和、多租户配额隔离。
>
> 一句话：**STD 回答「哪台机器闲」，PRO 回答「这个请求该给谁」。**

**STD 客户怎么路由**：写确定性规则即可——关键字分流（「翻译」→fast 档）、上下文长度分流（>8K → 大模型）、结构分流（含代码块 → 代码模型），不命中走 auto 全池负载。**注意 STD 的规则路由同样可以做异构模型分流**（如代码→8B、长文→27B），与 PRO 的差别不在「能不能分」，而在「**靠人写死规则 vs 语义自动理解**」——关键词规则对说法变化敏感（「要的」「重新输出」这类无信号词的短确认已靠 §9.6 的继承机制兜底，但语义指代类话术只有 PRO 的 embedding 能本质覆盖）。**STD 不做图像路由**：规则目标为图像模型时返回明确 403 提示升级，不静默降级到对话模型。

**PRO 客户加什么**：规则匹配从「死词」升级为「意思」——语义例句 3~5 条覆盖长尾说法，漏词问题从根上消失；多轮对话的指代/省略（「要的」「这个函数有问题吗」）经全对话语义向量判断，路由连续性有本质解；新规则先开**影子模式**跑一天看回放再启用；α 滑块全局调松紧；**图像路由开通**——生图规则命中后 chat 端点直接出图（见 8.7 桥接）。

**ENT 客户加什么**：面向对外卖 API 的运营方——**前缀亲和**（同会话钉实例，KV cache 复用降 TTFT）、**租户隔离**（每客户 API Key + 模型白名单 + token 计量）、裁判模型仲裁疑难流量、引擎自学习统计。

### 9.3 模型参数（成本×阈值双旋钮）

规则页底部：每个在线模型的**成本权重**（同优先级命中时成本小者优先——省钱场景把贵模型调高）与**置信度阈值**（语义路由该模型的默认门槛）。

### 9.4 决策回放与统计

- **审计页「路由决策回放」**：最近 500 条决策——提问/命中规则/目标/置信度/信号/耗时，影子命中斜体区分
- **规则页统计行**：总决策数/命中率/影子命中/每规则均置信度与均耗时（影子转正前先看这里的真实表现）

### 9.5 前缀亲和（ENT）

相同前缀（首消息前 64 字符指纹）的请求优先回到**上次同一实例**——KV cache 复用降低 TTFT，30 分钟滚动 TTL，实例离线自动失效。

### 9.6 多轮对话路由连续性（短确认继承）

**问题**：多轮对话中用户的后续轮往往是短确认/延续话术——「要的」「好」「重新输出」「再来一遍」。这类话本身**没有任何路由信号**（无关键词、长度短、无结构特征），规则全部落空后会掉到默认负载池，导致「上一轮在代码模型、这一轮掉到通用大模型」的上下文断裂。

**机制**（STD 起全档位可用，无需配置）：Router 在调引擎决策前识别末条 user 消息——若是 ≤12 字的确认/延续类话术（要的/好/可以/嗯/继续/接着/重新输出/重写/复述/再来一遍/换一个/ok/yes 等），自动**回看对话历史，用最近的实质性提问做路由判断**，继承上一轮的路由结果。

- 只影响 `model=auto` 的请求；显式指定模型不干预
- 首轮就是短确认（无历史可继承）→ 正常全池负载
- 实质新话题不会被误吞：「重新设计一个架构」「重写一篇教程」这类含领域语义的话不在确认词表内，走正常路由
- 继承动作写引擎日志（`route inherit: ...`）与决策 hints（`inherited:true`）

**局限与升级路径**：词表覆盖常见确认/重写话术但无法穷尽（如「同上」「再发一次」）；PRO 的语义路由用全对话向量判断指代关系，是该问题的本质解。

### 9.7 授权降级行为

引擎 License 到期/降级时：PRO/ENT 条件（语义/裁判）自动跳过（规则列表标灰提示），STD 条件继续工作；**所有跳过分段在决策里明示**，绝不静默漏配。图像路由随档位收回：降至 STD 后 `/v1/images/*` 与 chat→image 桥接立即返回 403（升级提示），对话路由不受影响。

**示例——三层路由策略**：
```
规则1（priority 300, ENT）：裁判「是否需要深度推理？」→ strong 档（27B）
规则2（priority 200, PRO）：语义例句「写代码/调报错/解释函数」阈值0.6 → Qwen3-Coder
规则3（priority 100, STD）：关键字「翻译/translate」→ fast 档（8B）
其余 → 默认负载均衡池
```

---

## 10. 多租户

![多租户](assets/06-tenants.png)

**创建租户**：标识（小写字母/数字/-_）+ QPS 上限 + **模型白名单**（ENT，逗号分隔，空=不限）→ 签发 API Key（`hs-tnt-...`）。

> ⚠ **API Key 仅在创建时展示一次**，请立即保存；丢失只能删除重建。

**能力**：
- **QPS 限流**：滑动窗口（1s），超限 429
- **模型白名单**（ENT `tenant_isolation`）：该租户请求白名单外模型 → 403 并提示可用清单；`auto` 模式自动收敛到白名单内模型。行内「编辑」可随时调整
- **用量计量**：prompt/completion tokens 按租户累计（表内 TOKENS 列），供计费/导出
- **删除租户**：Key 立即失效（反查索引同步清除）

**示例**：给「售前演示」租户只开放 8B 快模型：
```
租户: demo-sales, QPS 5, 白名单: Qwen3-8B
```

---

## 11. 授权体系（License）

两层授权，Ed25519 签名 + 集群指纹绑定，**气隙离线激活**（无需联网）。

### 11.1 两层结构

| 层 | 内容 | 形式 |
|---|---|---|
| **软件基本 License** | 平台全部基础能力（纳管/监控/终端/租户/规则路由/分发）+ HSE-STD | 订阅年费 **或** 买断（永久当前大版本，跨版本升级购维护包） |
| **路由引擎 License** | HSE 能力包（STD/PRO/ENT） | 前提 = 基本 License 有效 |

### 11.2 版本能力位

| 能力位 | STD | PRO | ENT |
|---|---|---|---|
| 关键字/上下文/结构信号、优先级、成本决胜、档位、fail-open | ✓ | ✓ | ✓ |
| 语义例句路由、决策回放、α 激进度 | | ✓ | ✓ |
| **图像路由**（/v1/images/*、chat→image 桥接） | | ✓ | ✓ |
| 裁判、前缀亲和、自学习统计、租户隔离 | | | ✓ |

> 能力位 `image_route` 为 v1.0.1 新增；旧证 caps 快照无此位时按档位（PRO/ENT）自动兜底放行，无需重签。

### 11.3 到期语义（生产友好）

- **引擎包到期** → 只降级到 STD（基础信号继续）
- **基本 License 到期** → 30 天宽限期（黄色横幅提醒）→ 超期后**管理面只读**（红横幅），**流量面永不主动掐断**——跑着的推理服务不受影响
- **买断制** → 不过期；版本范围（version_cap）约束可运行的大版本

### 11.4 激活流程

1. 「系统设置 → 授权」复制**集群指纹**，发给商务
2. 商务用签发工具（`hs-license-tool-gui.exe`）签回 license JSON
3. 粘贴到授权区 → 激活。状态区显示客户/模式/到期/节点上限/引擎版本与能力位
4. 「移除授权」回到未激活态（管理面只读）

### 11.5 节点上限

License 的 `max_nodes` 限制纳管节点数（0=不限）；超限时纳管/重装被 403 拒绝并提示扩容。

---

## 12. 语义引擎部署（Ollama）

语义例句路由（PRO）需要一个 embedding 服务。「系统设置 → 语义引擎」一键搞定：

1. **部署到**：本机（控制台所在机）或任一在线节点（下拉列出）
2. **API 端口**（默认 11434）、**模型名**（默认 bge-m3）、**模型存放位置**（留空=Ollama 默认目录）
3. 节点部署需临时填 SSH 凭证（**仅本次使用，不落库**）
4. 「部署并接入」→ 平台自动：检测 Ollama（无则安装）→ 拉取模型（数 GB，分钟级，事件流看进度）→ 健康检查 → 写入引擎配置（5 秒热更）

**本机部署的实现（v1.3.0 起为容器化）**：控制台检测宿主已有 Ollama 服务（先探 `127.0.0.1` 再探 LAN IP，有则直接复用）→ 无则自动在宿主 docker 起一个 `hengshu-ollama` 兄弟容器（镜像默认 `docker.m.daocloud.io/ollama/ollama:latest`，可用环境变量 `OLLAMA_IMAGE` 覆盖；模型落 named volume 持久）→ 经 HTTP API 拉模型（事件流每 10% 报进度）→ embedding URL 用宿主 LAN IP（控制台/HSE 容器都能回连）。宿主没挂 docker socket 时退回宿主进程直装（Linux `curl ollama.com/install.sh` / Windows winget）。

> 镜像站拉不动时：设 `OLLAMA_IMAGE=<你网络可用的镜像>`（如换 `docker.1panel.live/ollama/ollama:latest`）重试；或手工 `docker pull` 后重跑——检测到服务已就绪会自动复用。

状态行显示 `● 已接入 http://...`（绿）即语义路由可用。

**已有可用端点**（客户自建的 OpenAI 兼容 embedding 服务）→ 直接填 URL 点「接入」。

**α 激进度**滑块同页调整（保存即热更）。

---

## 13. 审计

![审计](assets/07-audit.png)

三个区：
- **集群事件流**：全平台事件（级别过滤：全部/AUDIT/WARN/ERR/OK），写操作审计（谁/何时/做了什么）
- **路由决策回放**（PRO）：HSE 最近 500 条决策全记录——影子规则效果评估的第一手数据
- **终端录屏**：Web 终端 asciinema 录屏文件列表与下载（.cast，可用 `asciinema play` 回放）

---

## 14. 系统设置

![系统设置](assets/08-settings.png)

| 区块 | 内容 |
|---|---|
| 运行信息 | 平台版本（衡枢 v1.3.0）、Router 端口、Redis 连通、登录态时长、气隙 tar 目录（只读） |
| **授权** | 集群指纹复制、license 粘贴激活/移除（见 §11） |
| **语义引擎** | Ollama 部署向导 + α 激进度 + 裁判端点（ENT）（见 §12；STD 时锁定提示） |
| **服务镜像库** | INSTALL_TAR_DIR 下镜像 tar 清单（自动解析 RepoTags/架构/大小）；每行可选手动推送节点；启动缺镜像时自动分发 |
| Webhook 通知 | 节点安装结果/高危拦截 POST 到指定 URL（可发测试事件） |
| 修改管理员密码 | 立即生效（Redis 覆盖环境变量哈希），改后重新登录 |
| 用户管理（admin） | 建用户/改角色/禁用/删除；viewer 只读、operator 运维、admin 全部 |
| 显示偏好 | 主题切换（默认深色 HUD / 浅色白底黑字，v1.2.0）；驾驶舱刷新间隔（2/4/10/30s，存本浏览器） |

---

## 15. 运维与排障

| 现象 | 排查 |
|---|---|
| 页面白屏 | Ctrl+Shift+R 强刷（版本更新后旧 chunk 404 会自动整页刷新）；仍白屏看页面顶部红色错误条内容 |
| 服务启动后 crashing | 事件流已抓日志尾部；常见于模型目录不完整（平台会 WARN 并自动补齐重拉）或显存不足 |
| 模型没自动拉取 | 确认启动命令含 `/models/<目录名>`；节点 Agent 是否新版（重装更新）；事件流找 `model ▸` 行 |
| 语义规则不命中 | 系统设置确认语义引擎「已接入」绿点；License 须 PRO+；阈值是否过高（先看影子模式回放得分） |
| 裁判全跳过 | ENT License + 裁判端点配置；裁判模型建议非推理型小模型（Qwen3-1.7B 级） |
| 多机 TP 失败 | 网卡须同二层链路；事件流看 Ray/NCCL 阶段日志；模型是否两台都分发完成 |
| 401 invalid api key | Key 错或租户已删；管理员 Key 看 `ROUTER_API_KEY` |
| 429 QPS limit | 租户限流命中——升配额或降并发 |

**日志位置**：Console/Router/HSE 容器 `docker logs <name>`；节点侧 Agent `docker logs hengshu-agent`；服务日志在节点卡片行内「日志」。

### 15.1 日常巡检 SOP

**每日**（2 分钟）：
1. 驾驶舱：节点全 online、无 crashing 服务、授权横幅无红
2. 事件流：过滤 ERR/WARN 过夜事件
3. 平均 TTFT 与吞吐是否在基线区间

**每周**（10 分钟）：
1. 审计页：决策回放抽查（影子规则得分是否符合预期）
2. 租户用量：TOKENS 列对账
3. 磁盘：控制台录屏目录、节点模型目录水位
4. License 到期日确认（订阅制提前 2 周续费）

### 15.2 备份与恢复

**需要备份的只有三样**：
| 内容 | 位置 | 方法 |
|---|---|---|
| 全量状态（节点/规则/租户/license/会话） | Redis | `redis-cli --rdb /backup/hengshu-$(date +%F).rdb` 或 BGSAVE 拷走 dump.rdb |
| 终端录屏 | `TERM_RECORD_DIR` | 直接目录拷贝 |
| License 私钥 | 签发工具 `license_keys\` | **离线保险柜/UKey，不入任何服务器** |

**恢复**：新 Redis 导入 rdb → 三件套指过来重启 → 全部状态回来（Console 无状态）。节点 Agent 不需重装（心跳自动续上）。

### 15.3 升级 SOP

1. 新版本 tar 放到 `INSTALL_TAR_DIR`（或新机器 docker load）
2. 逐个替换组件容器（Console → Router → HSE，顺序无关，业务不中断：Router 最后换影响最小）
3. **所有节点执行「重装」**（Agent 升级，新心跳字段生效）
4. 浏览器 Ctrl+Shift+R 强刷控制台
5. 跑一遍 §2.5 验证清单
6. 更新本文档版本与截图（文档维护者）

### 15.4 故障决策树

```
平台打不开？
├─ 8080 不通 → Console 容器挂了 → docker logs hengshu-console
├─ 能开但白屏 → 强刷；顶部红条看错误；还不行查 dist 是否最新
└─ 能开没数据 → Redis 断（设置页 Redis 状态红）→ 恢复 Redis

请求不通（9000）？
├─ 401 → Key 问题（租户删了/管理员 Key 不对）
├─ 429 → 租户限流
├─ 503 no live instance → 节点离线或服务 stopped → 节点管理页看状态
├─ 503 model has no live instance → 该模型服务没起/崩了 → 事件流看 crashing
└─ 502 上游错 → 实例活着但 vllm 出错 → 节点卡片「日志」

路由不按预期？
├─ 规则没命中 → 审计页回放看 skipped 原因（能力位不够会明示）
├─ 语义不工作 → 语义引擎状态/授权版本/阈值
└─ 引擎整体不决策 → HSE 挂了会自动降级普通负载均衡（流量不受影响），查 :9100
```

---

## 16. 生产强化（T1-T5，v1.2.0 之后引入）

> 本节五个强化项以「不改架构、不改交付形态」原则落地，默认行为全部向后兼容。

### 16.1 流式重试边界（T1）

流式请求的成功判定点收紧为「读到上游首个 SSE 行」：
- **首 token 前失败**（连接拒/5xx/超时）→ 正常迁移重试，客户端零字节零重复
- **首 token 后上游断流** → 禁止迁移（防拼接乱码），客户端收到结构化 SSE 错误
  `data: {"error":{"message":...,"type":"upstream_interrupted","retryable":true}}` + `[DONE]` 正常关闭
- 非流式路径行为不变

### 16.2 调度打分 v2 与 shadow 模式（T2）

`SCHEDULER_MODE` 环境变量三档（router）：
- `v1`（默认）：线性加权 0.35·GPU + 0.25·VRAM + 0.25·队列 + 0.15·TTFT，行为不变
- `v2`：以**排队数 / KV cache 占用率 / 滑动窗口实测 TTFT** 为主信号（直接决定预计首 token 时延）；GPU util/VRAM 降级为准入闸门（≥98%/99% 分数 ×0.01 排尾不剔除）。权重 env 覆盖：`SCHED_V2_W_WAITING/_KV/_TTFT`（默认 0.45/0.30/0.25）
- `shadow`：v1 生效，v2 同步计算，决策记录写 `hs:shadow:log`（500 环）+ 日志行

分析：`python scripts/shadow-report.py --redis ...` 输出 v1/v2 一致率与分歧分差分布——**切 v2 前先跑 shadow 攒数据**。

### 16.3 Redis 单点降级（T3）

Redis 不可用时网关不返回 5xx：
- 租户鉴权走进程内 LRU 缓存（`AUTH_CACHE_TTL` 默认 300s；**没见过的 key 仍 401**）
- sticky 会话降级为普通调度，响应头 `X-Hengshu-Degraded: sticky`（另有 registry_snapshot/auth 标记）
- 计量落本地 WAL（`{data_dir}/usage-wal.jsonl`），恢复后 10s 轮询幂等补写（request_id 经 `hs:wal:applied` 去重）
- 实例清单用内存快照路由（快照内死实例由重试迁移兜住）
- 限流/规则/亲和/统计/事件流：放行或跳过 + 降级日志

### 16.4 双维限流与计量拆分（T4）

- 租户限流改 **TPM（token/min，60s 滑窗）+ 并发数** 双维；QPS 保留为可选第三维（新建租户默认不启用）
- 429 响应体结构化：`{"detail":{"type":"rate_limit","dimension":"tpm|concurrency|qps","retry_after":秒}}`
- 计量拆分 `tokens_in_total` / `tokens_out_total`，旧 `tokens_total`（=in+out）续写兼容
- TPM 为滞后口径（输出完成后计入；请求前按输入长度/4 估算）——业界同口径

### 16.5 节点凭据加密强化（T5）

- 密钥来源三级解析：`HENGSHU_CRED_KEY` → `HENGSHU_CRED_KEY_FILE`（密钥文件）→ 旧 `MASTER_KEY`（兼容）
- **内置 dev 默认值视为未配置：console 启动即报错**，本地开发显式 `HENGSHU_CRED_INSECURE_DEV=1` 豁免
- 每次使用凭据写 AUDIT 审计（who/节点/动作/时间，事件流可见）；明文不落日志/堆栈
- 迁移脚本（历史明文就地加密，dry-run 默认）：`python scripts/migrate_cred_encrypt.py --redis ... [--apply]`
- ⚠️ 密钥一经设定不可轻易更换（换了旧密文全解不开，需重录节点凭证）

### 16.6 可复现压测基线（T0）

- `bench/config.yaml` 钉死版本矩阵+负载（vLLM 版本/模型/量化/GPU/并发档 8-128/输入 512tok/输出 256tok/temperature 0/seed 42）
- `scripts/bench-baseline.sh control-up` 起对照组（4×vLLM + nginx 轮询）→ `run-control` / `run-hengshu` 双侧同口径压测（vLLM 自带 `vllm bench serve`，平台不自写压测工具）→ `report` 一行对照数字
- 结果统一格式落 `bench/results/{date}-{target}.json`；同配置连跑两次 TTFT P95 偏差 <5%（`bench-normalize.py repro A B` 校验）

---

## 17. AutoOps 自治运维

> v1.3.0 引入。设计铁律：日志/指标/事件走结构化存储（SQLite FTS5 全文检索），**绝不进向量库**；知识才走 RAG；不联外网任何调用；不占生产 GPU；LLM 永不直接触发动作（LLM 端点留空=纯规则模式，全功能可用）。

「设备画像」页（侧栏 → 设备画像）是 AutoOps 的总入口：节点健康矩阵 + 命中规则 + 趋势预警 + 运维助手对话 + 自愈动作台账。

### 17.1 设备画像（S0 地基）

Agent 每 60 秒随心跳上送健康档案，Console 落 SQLite（30 天滚动）：

| 采集项 | 内容 |
|---|---|
| 磁盘 | 各挂载点用量 + **7 日斜率**（GB/天，预测写满时间） |
| GPU 硬件健康 | ECC 错误（可纠正/不可纠正）、Retired Pages、Throttle 降频原因（pynvml 优先，nvidia-smi 降级） |
| dmesg Xid | 内核 GPU 致命错误码（游标去重，需 agent 容器 `--privileged`，未授权时静默为空） |
| 容器事件 | OOMKilled / 非零退出 / 崩溃循环 |
| 网络 | 节点间 RTT、丢包 |

**健康分**（扣分制，可解释）：ECC 不可纠正 -40 / Retired Pages -10~-30 / Xid 每条 -15 / 崩溃循环 -25 / 磁盘 -5~-15。行点击展开该节点命中的规则卡（严重级色条 + 诊断 + 可复制处置命令）。

### 17.2 故障规则库（S1）

YAML 声明式规则（`console/backend/app/ops_rules/`，自带 15 条覆盖 12 类故障）：

- **事件型**：`event_type` + `exit_code` + `log_contains`（AND）+ `max_age_s` 新鲜度门槛（修好的服务不被旧事件盖过）
- **指标型**：`metric`（支持尾缀通配 `disk_used_pct:*`）+ `op`（gt/lt/ge/le）+ `threshold` + `sustained_s` 防毛刺
- **Xid 对照表**：`xid_codes.yaml`（13/31/43/45/48/63/64/79/94/95 等），诊断文案自动拼接含义
- 用户自定义规则放 `ops_rules/rules.d/` 目录热加载

内置规则示例：vllm-oom-during-load / runtime-oom / kv-high / mem-fragment / crash-loop / heartbeat-lost / disk-full / gpu-thermal / ecc-uncorrectable / xid-error / net-degraded / port-conflict / image-missing / vllm-kv-insufficient（显存预算不足 → 建议降 max-model-len/提利用率/换量化版）。

### 17.3 趋势预测（S2）

- **磁盘写满预测**：7 日线性回归，斜率 >0 时给出预计写满日期
- **硬件故障风险**：ECC + Retired Pages + Xid 斜率联合评估
- **容量趋势**：KV 占用 + 队列 + P95 TTFT 联合评估扩容窗口
- 画像页「趋势预警」区集中展示

### 17.4 运维助手（S3 对话层）

画像页内对话块，**两段式回答：【依据】（引用日志/指标证据）+【建议操作】**；意图路由六类：

| 意图 | 数据源 |
|---|---|
| 问候 | 简短自我介绍（不刷屏） |
| 日志查询 | node_events SQL 检索（**绝不走向量库**） |
| 知识问答 | bge-m3 RAG（未命中回退规则库） |
| 健康查询 | 节点画像/集群概览 |
| 建议 | 规则引擎诊断 |
| 执行 | 命中自愈白名单动作（L2+ 需确认） |

LLM 端点（系统设置 → AutoOps 区）可配本机/集群节点/客户端点；**留空=纯规则模板，全功能可用**；LLM 挂掉自动降级规则模式。

### 17.5 自愈执行器（L0-L3 分级）

| 级别 | 行为 |
|---|---|
| **L0 只诊断** | 只出报告，不动手 |
| **L1 建议（默认）** | 出报告 + 处置建议，人工执行 |
| **L2 确认后执行** | 动作台账 `awaiting_confirm`，10 分钟内人工确认，超时默认拒 |
| **L3 自动执行** | 白名单动作自动跑（逐项勾选启用） |

**白名单仅三动作**：重启服务容器 / 清过期日志 / 清 /tmp 缓存（路径双端白名单校验）。

**永久禁止（硬编码，不可配置）**：改模型参数 / 删数据 / 改网络 / 重装节点 / 动 license / 动凭据 / **同一动作同时在 >1 节点执行（防雪崩，全局串行锁）**。

**免责链**：事前快照 → 执行 → 30s/60s 双次验证 → 失败自动升级告警 → 全程审计事件（`aiops_actions` 台账，画像页可见每条动作的状态与回执）。

### 17.6 设置与排障

- **系统设置 → AutoOps 区**：自愈级别（L0-L3）/ L3 动作逐项勾选 / LLM 端点 / 日志保留天数（默认 30）；禁止清单明示
- 旧版 agent 无 `/services/restart`、`/ops/cleanup` 端点 → 动作记 failed 不炸，重装 agent 后齐全
- L3 自动触发接线已备未启用（规则命中 → 自动 execute 的最后一道闸，按需开启）


- **平台版本**：`v1.3.0`（`pyproject.toml` 单一事实源；`/api/healthz`、系统设置页可见；git tag 同号）
- **本文档版本**：v1.3.0，与平台版本对应
- **更新纪律**：平台功能迭代 → 升版本号（git tag）→ 本文档同步修订并重标版本；截图随 UI 变更重截
- **升级动作**（平台侧）：组件 tar 重打（`scripts/build-all-tars.sh`）→ docker load 替换 → **所有节点「重装」一遍 Agent**（新能力靠心跳上报生效）

### 变更记录

| 文档版本 | 平台版本 | 日期 | 要点 |
|---|---|---|---|
| v1.0 | v1.0.0 | 2026-10-21 | 首版：平台 P0-P2 全量 + HSE STD/PRO/ENT + 授权两层制 + 自定义框架服务（image/custom） |
| v1.0.1 | v1.0.1 | 2026-10-23 | 三档路由策略完整章节（9.2 总览表）；图像路由收紧为 PRO/ENT 能力位（image_route）；chat→image 桥接（8.7，含 stream/SSE 心跳保活）；模型选择 auto/* 同义语义；节点运维（重启 Docker/删除真机清理）；驾驶舱 HSE 决策面板 |
| v1.1.0 | v1.1.0 | 2026-10-23 | 多机并行完善（6.4）：PP/TP 策略选择（PP 默认——无 NVLink 官方推荐）+ 节点 GPU 数心跳上报与同构校验 + NCCL 互通自检可选前置 + 启动对话框策略区清晰化 |
| v1.2.0 | v1.2.0 | 2026-10-26 | 规则条件组合逻辑 OR/AND（语义路由灵活化，9.2）；chat→image 桥接 URL 暂存+流式心跳；会话分布按真实落点模型聚合；服务自动恢复（外部停止拉起，6.5）；节点 stale 状态判定；品牌整合（Logo/版权）；主题系统（浅色）；前端统一版本源 |
| v1.3.0 | v1.3.0 | 2026-11-01 | **生产强化五连（T0-T5，16 章）**：流式重试边界/调度 v2+shadow/Redis 降级/双维限流+计量拆分/凭据加密强化；可复现压测基线（16.6）。**驾驶舱改版**：租户分布环形图+模型用量排行三层重叠（log 轴）+事件流占两列。**AutoOps 自治运维（17 章）**：设备画像/故障规则库/趋势预测/运维助手对话+L0-L3 自愈执行器。**路由与可靠性**：三档定位明确化（§9.2：STD 答「哪台机器闲」、PRO 答「这个请求该给谁」）；多轮对话路由连续性（§9.6 短确认继承）；上游 4xx 原样透传；野容器自动纳管；镜像公私分类+模型获取链定序（本地→模型库→他机→在线拉）；NCCL 测试单点编排（§5.4）；图像桥接防伪造+注入标记清洗+图片 CORS。**一键安装**：Linux `install.sh` / Windows `install.ps1`，GitHub Release 托管全部交付 tar（image-server 分卷），零提问安装+网页自主配置；redis 部署改 AOF 持久化 |

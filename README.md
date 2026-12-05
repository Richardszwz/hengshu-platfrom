# 衡枢 HENGSHU · 多机推理 API 负载均衡平台

> 万流归一，衡以分之。

**中文** | [English](README_EN.md)

统一 OpenAI 兼容入口（VIP:9000），SSH 纳管异构推理机集群：语义/规则智能路由 + 评分调度（v1/v2/shadow）+ 会话保持 + 流式故障迁移 + 多机 PP/TP 并行（Ray + vLLM），控制台（:8080）全节点可部署，气隙 tar 交付。商业化两层授权：基本 License + HSE 引擎 STD/PRO/ENT 能力位（Ed25519 气隙激活）。

**当前版本 v1.3.0**

## 组件

| 组件 | 说明 | 端口 |
| --- | --- | --- |
| `router/` | OpenAI 兼容网关：评分调度（v1 线性 / v2 排队·KV·窗口TTFT / shadow 影子对比）、sticky 会话、首 token 边界流式重试（出流后断流发结构化 SSE error 不拼接）、X-Type 规则路由、多租户 Key + TPM/并发/QPS 三维限流 + in/out 拆分计量、Redis 降级（鉴权 LRU / 计量 WAL / 快照路由） | 9000 |
| `hse/` | HSE 路由引擎（独立进程）：关键词/上下文/结构/语义(bge-m3 KNN)/裁判五信号，AND/OR 组合逻辑，α 激进度，回放审计 | 9100 |
| `console/` | 管理控制台（Vue3 HUD）：驾驶舱（QPS/水位/会话分布/事件流）、节点管理（GPU 列/stale 判定/重启 Docker/真机清理）、服务镜像库+自动分发、Web 终端（审计录屏）、租户、规则、审计、多用户角色、主题切换 | 8080 |
| `agent/` | 节点 Agent：心跳 + GPU/KV/窗口TTFT 采集 + 服务管控（docker/process 双后端，崩溃循环抓日志、外部停止自动恢复） | 9100 |
| `dist/*.tar` | 气隙交付产物（agent/hse/image-server，installer 按 `uname -m` 自动选 x86_64/aarch64） | — |

## 服务类型与路由

- **chat / embedding / image / custom** 四类服务：图像（Qwen-Image 等 diffusers 格式）走 `/v1/images/generations` 直通 + chat→image 流式桥接（出图等待期 SSE 心跳保活，图片暂存 URL 内联）；custom 仅纳管不进路由池
- **语义路由**（PRO/ENT）：规则例句 + bge-m3 embedding KNN——说法怎么变都能理解（实测「生成一张夕阳下的橘猫的图片」「画个星空」等 6 变体全命中，干扰项不误中）
- **能力位分档**：STD（关键词/上下文/结构）→ PRO（+语义/回放/α/图像路由）→ ENT（+裁判/亲和/自动/多租户隔离）

## 硬件支持矩阵

| 平台 | 架构 | GPU 采集路径 | 状态 |
| --- | --- | --- | --- |
| x86 + NVIDIA（L4 / RTX 5090 D / RTX 6000 / L40S / H100 PCIe） | amd64 | pynvml（`--gpus all` 标准容器栈） | **X86-1 真机在役**（Qwen3-8B 服役） |
| Jetson（Orin 等） | arm64 | tegrastats（容器内注入）；无则 pynvml/降级 | 解析单测覆盖 |
| DGX Spark（GB10 统一内存） | arm64 | pynvml；显存 NotSupported 自动降级 `/proc/meminfo` 近似 | **S1/S3 真机已验证**（Qwen-Image-2.1 出图 82s 端到端） |

推理服务容器统一 `--gpus all` + `--restart unless-stopped`；模型缺失自动他机拷贝/在线拉取（**完整性校验后才下发启动**）；镜像缺失走镜像库推送（宿主机共享卷 docker load）。

## 快速开始（一键安装，生产/演示）

### 方式 A：桌面 APP（推荐给普通用户）

下载对应平台的安装包（Windows `.exe` / Linux `.deb` 或 `.AppImage`，仅约 8MB——镜像在安装向导里按需拉取），双击安装后桌面出现「衡枢 HENGSHU」图标。APP 内完成：环境检测 → 选源（Gitee/GitHub）→ 一键安装（日志全程可视）→ 打开控制台。已装好的机器上它即是启动器（服务启停 + 一键进控制台）。

构建安装包：Windows 本仓 `desktop/` 下 `npm run tauri build`；Linux 在目标架构机器上跑 `bash desktop/build-linux.sh`（Spark=aarch64 产出 deb+AppImage）。

### 方式 B：命令行一键脚本（服务器/极客）

**Linux**（x86_64 / aarch64，自动探测）：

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

零提问安装：自动从 GitHub Release 拉取本架构交付 tar（**sha256 逐包校验**，断点续传，重跑幂等跳过）→ docker load → 起 redis（AOF 持久化）+ console :8080 + router :9000 + hse :9100 → 健康验收。admin 密码 / API Key / 主密钥全部**自动生成并打印**，同时落盘 `~/hengshu/.env`（仅属主可读）。License 激活、节点纳管、路由规则、语义引擎、模型库等全部安装后打开网页自主配置。

**GitHub 资产 CDN 被拦（curl 错误 28 / SSL timeout）时走镜像站**：`curl -fsSL https://gh-proxy.com/https://raw.githubusercontent.com/.../install.sh | HS_MIRROR=https://gh-proxy.com/ bash`（release 下载全部走镜像前缀）。

常用选项：`--dir PATH` 安装目录 ｜ `--with-image-server` 同时拉图像服务 tar（约 13GB）｜ 已装平台后补拉图像包：`install.sh --image-server-only`。环境变量覆盖：`HS_ADMIN_PASSWORD` / `HS_LAN_IP` / `HS_VERSION`。

## 快速开始（开发）

```bash
bash scripts/dev-up.sh           # console :8080 + router :9000 + fakeredis
cd console/frontend && npm run dev   # 前端热更（可选）
```

登录：admin / `hengshu-dev`（`ADMIN_PASSWORD_HASH` 由 `scripts/gen_admin_hash.py` 生成）。生产部署必须配置 `HENGSHU_CRED_KEY`（节点凭据 AES-GCM 主密钥，未配置启动即报错；本地开发显式 `HENGSHU_CRED_INSECURE_DEV=1` 豁免）。

多用户：「系统设置 → 用户管理」（admin 可见）。角色：`viewer` 只读 / `operator` 运维 / `admin` 全部。

## 添加节点

控制台「节点管理 → 添加节点」：node_id + IP + SSH 用户/密码（或私钥）→ SSH 推送安装 Agent 容器。
安装器按 `uname -m` 选择 `dist/agent-x86_64.tar` / `dist/agent-aarch64.tar`，TOFU 指纹入库，Redis 地址取 `REDIS_ADVERTISE`（真机跨网段必配）。

构建双架构 tar：`bash scripts/build-agent-tars.sh`（需要 Docker Desktop + buildx）。

## 租户与限流

- 租户管理页创建租户 → 得到 `hs-tnt-...` Key；Router 认 admin key（`ROUTER_API_KEY`）与租户 Key
- 三维限流：**TPM（token/min）+ 并发数** 为主，QPS 可选第三维（默认不启用）；超限 429 结构化返回 `{dimension, retry_after}`
- 计量拆分 `tokens_in_total` / `tokens_out_total`（旧 `tokens_total` 续写兼容）
- 规则路由：`X-Type: code`（或 `body.type`）→ 控制台规则表改写目标模型

## 压测基线（可复现，vLLM 自带工具）

```bash
scripts/bench-baseline.sh control-up     # 4×vLLM + nginx 轮询对照组
scripts/bench-baseline.sh run-control    # 对照组压测（vllm bench serve）
scripts/bench-baseline.sh run-hengshu    # 衡枢同口径压测
scripts/bench-baseline.sh report         # 一行对照数字
```

`bench/config.yaml` 钉死版本矩阵与负载参数（模型/量化/并发档 8-128/输入输出长度/seed 42），结果落 `bench/results/{date}-{target}.json`，同配置连跑两次 TTFT P95 偏差 <5% 可复现。

## Webhook

`HENGSHU_WEBHOOK_URL` 环境变量启用：`install.result`（节点安装成败）、`terminal.blocked`（高危命令拦截）。

## 测试

```bash
cd agent && pytest tests            # 28
cd router && pytest app/tests       # 45
cd console/backend && pytest tests  # 45
cd hse && pytest app/tests          # 28
pytest scripts/tests                # 3（基线工具）
```

## 文档

- **用户指南**：`docs/USER_GUIDE.md`（Word 版 `docs/衡枢HENGSHU-用户指南-v1.3.0.docx`，与版本绑定同步迭代）
- 许可证签发：`dist/license-tool`（CLI+GUI，Ed25519 气隙激活）

## 尚未实现（P3）

- N 主一备 VIP 漂移（Keepalived）、HA 控制台

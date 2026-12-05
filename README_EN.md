# HENGSHU · Multi-Node LLM Inference API Load Balancer

> All streams converge; Heng (balance) divides them wisely. — 万流归一，衡以分之。

[中文](README.md) | **English**

A single OpenAI-compatible entry point (VIP :9000) that turns a fleet of heterogeneous GPU inference machines into one managed cluster: score-based scheduling + session affinity + automatic failover, with a web console (:8080), one-command node onboarding, and air-gapped offline delivery via dual-architecture tar packages.

**Current version v1.3.0**

## Why HENGSHU

Running multiple LLM instances across several GPU servers usually means fragmented endpoints, blind round-robin, broken multi-turn conversations, and manual ops. HENGSHU gives you:

- **One OpenAI-compatible endpoint** — clients keep using the standard SDK, `model=auto` or pinned
- **Load-aware scheduling, two generations** — v1 linear scoring (GPU/VRAM/queue/TTFT), v2 predicts TTFT from queue depth + KV-cache occupancy + sliding-window TTFT (GPU util demoted to admission gate); `SCHEDULER_MODE=shadow` runs both and logs divergences
- **Session affinity** — sticky routing hits instance KV cache; on failure, conversation history is replayed from Redis and rebound automatically
- **Stream-safe failover** — retry migration only before the first token; after that, clients get a structured SSE error (`upstream_interrupted`, retryable) instead of garbled half-responses
- **Multi-node PP/TP parallelism** — Ray + vLLM tensor/pipeline parallelism across nodes, so oversized models deploy as one logical instance
- **Node lifecycle management** — SSH push-install of the Agent, heartbeat health, crash-loop log capture, auto-recovery from external stops, Web terminal with audit recording
- **HSE routing engine** (licensed STD/PRO/ENT): keyword/context/structure signals → bge-m3 semantic KNN → small-LLM judge, AND/OR condition logic, route-replay decision auditing; image-gen routing (`/v1/images/generations` + chat→image streaming bridge) on PRO/ENT
- **Tenant governance** — TPM (tokens/min) + concurrency dual-dimension rate limiting (QPS optional), split in/out token metering, model whitelists
- **Redis-outage degraded mode** — auth LRU cache, metering WAL with idempotent replay, registry snapshots; the gateway never 5xx's on Redis loss
- **Air-gapped delivery** — amd64 + arm64 tar packages; Ed25519-signed license activated offline; **production traffic is never cut on license expiry**

## Components

| Component | Role | Port |
| --- | --- | --- |
| `router/` | OpenAI-compatible gateway: v1/v2/shadow scoring scheduler, sticky sessions, first-token-bounded stream failover, `X-Type` rule routing, tenant keys + TPM/concurrency/QPS limits + split in/out metering, Redis degraded mode | 9000 |
| `hse/` | HSE routing engine: keyword/context/structure/semantic(bge-m3)/judge signals, AND/OR logic, α aggressiveness, replay audit | 9100 |
| `console/` | Admin console (Vue3 HUD): dashboard, nodes (GPU column, stale detection, Docker restart, real cleanup), image registry + auto-distribution, Web terminal (asciinema audit), tenants, rules, audit log, themes | 8080 |
| `agent/` | Node agent: heartbeat + GPU/KV/window-TTFT metrics + service control (docker/process backends, crash-loop log capture, auto-recovery) | 9100 |
| `dist/*.tar` | Air-gap deliverables (agent / hse / image-server); installer picks x86_64 / aarch64 by `uname -m` | — |

## Hardware Support Matrix

| Platform | Arch | GPU telemetry | Status |
| --- | --- | --- | --- |
| x86 + NVIDIA PCIe (L4 / RTX 5090 D / RTX 6000 / L40S / H100 PCIe) | amd64 | pynvml (`--gpus all`) | **X86-1 in production** (serving Qwen3-8B) |
| Jetson (Orin family) | arm64 | tegrastats injection; pynvml fallback | parser unit-tested |
| DGX Spark (GB10 unified memory) | arm64 | pynvml with `/proc/meminfo` fallback | **verified on real hardware (S1/S3)** — Qwen-Image-2.1 image gen 82s end-to-end |

Inference service containers uniformly run with `--gpus all` + `--restart unless-stopped`; missing models are auto-copied from peer nodes or pulled online (**integrity-verified before launch is issued**); missing images are pushed from the image registry (docker load via host shared volume).

## Quick Start (One-Command Install, Production/Demo)

### Option A: Desktop App (recommended for regular users)

Download the installer for your platform (Windows `.exe` / Linux `.deb` or `.AppImage`, only ~8MB — images are pulled on demand inside the install wizard), double-click to install, and a "衡枢 HENGSHU" icon appears on the desktop. The app walks you through everything: environment checks → source selection (Gitee/GitHub) → one-click install (live logs) → open the console. On an already-installed machine it doubles as a launcher (service start/stop + one-click console access).

Build the installers: on Windows run `npm run tauri build` under `desktop/` in this repo; on Linux run `bash desktop/build-linux.sh` on a machine of the target architecture (Spark = aarch64 produces deb + AppImage).

### Option B: One-command CLI install (servers / power users)

**Linux** (x86_64 / aarch64, auto-detected):

```bash
curl -fsSL https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.sh | bash
```

**On mainland-China networks, prefer the Gitee mirror** (~2MB/s in practice vs ~50KB/s via GitHub):

```bash
curl -fsSL https://gitee.com/xbohan/hengshu-platfrom/raw/main/scripts/install.sh | HS_SOURCE=gitee bash
```

**Windows** (PowerShell, requires Docker Desktop):

```powershell
irm https://raw.githubusercontent.com/Richardszwz/hengshu-platfrom/main/scripts/install.ps1 | iex
```

Zero-question install: pulls the arch-matched delivery tar from GitHub Release (**sha256-verified per package** against the release manifest, resumable downloads, idempotent re-runs that skip completed steps) → docker load → starts redis (AOF persistence) + console :8080 + router :9000 + hse :9100 → health check. Admin password / API key / master key are all **auto-generated and printed**, and also saved to `~/hengshu/.env` (owner-readable only). License activation, node onboarding, routing rules, semantic engine, and model library are all configured via the web UI after install.

**If GitHub's asset CDN is blocked (curl error 28 / SSL timeout), install through a mirror**: `curl -fsSL https://gh-proxy.com/https://raw.githubusercontent.com/.../install.sh | HS_MIRROR=https://gh-proxy.com/ bash` (all release downloads then use the mirror prefix; on Windows set `$env:HS_MIRROR` before running `install.ps1`).

Common options: `--dir PATH` install directory | `--with-image-server` also pulls the image-service tar (~13GB) | on an already-installed platform: `install.sh --image-server-only`. Env overrides: `HS_ADMIN_PASSWORD` / `HS_LAN_IP` / `HS_VERSION`.

## Quick Start (Development)

```bash
bash scripts/dev-up.sh           # console :8080 + router :9000 + fakeredis
cd console/frontend && npm run dev   # optional frontend hot reload
```

Login: `admin` / `hengshu-dev` (hash via `scripts/gen_admin_hash.py`). Production deployments must set `HENGSHU_CRED_KEY` (AES-GCM master key for node credentials — startup fails without it; local dev exempts via `HENGSHU_CRED_INSECURE_DEV=1`). Multi-user roles: `viewer` (read-only) / `operator` (nodes, services, rules, tenants) / `admin` (all + users + Web terminal).

## Adding a Node

Console → Nodes → Add: node_id + IP + SSH credentials → the installer pushes the Agent container, selecting `agent-x86_64.tar` or `agent-aarch64.tar` by `uname -m`. TOFU fingerprint is recorded; cross-subnet nodes need `REDIS_ADVERTISE` set.

Build dual-arch tars: `bash scripts/build-agent-tars.sh` (Docker Desktop + buildx).

## Tenancy & Routing

- Create a tenant in the console → get an `hs-tnt-...` key; the router accepts both the admin key (`ROUTER_API_KEY`) and tenant keys.
- Three-dimension rate limiting: **TPM (tokens/min) + concurrency** as the primary dimensions, QPS optional (off by default); over-quota returns a structured 429 `{dimension, retry_after}`.
- Metering splits into `tokens_in_total` / `tokens_out_total` (legacy `tokens_total` kept for continuity).
- Rule routing: client header `X-Type: code` (or `body.type`) rewrites the target model via console rules.

## Service Types

- **chat / embedding / image / custom** service types: image models (diffusers-format, e.g. Qwen-Image) are served directly via `/v1/images/generations`, plus a chat→image streaming bridge (SSE heartbeats while the image generates, result inlined as a staged URL); custom services are onboarded but stay out of the routing pool.
- **Semantic routing** (PRO/ENT): rule example sentences + bge-m3 embedding KNN — paraphrases hit reliably, decoys don't.
- **Capability tiers**: STD (keyword/context/structure) → PRO (+semantic/replay/α/image routing) → ENT (+judge/affinity/automation/tenant isolation).

## Benchmark Baseline (Reproducible)

```bash
scripts/bench-baseline.sh control-up     # 4×vLLM + nginx round-robin control group
scripts/bench-baseline.sh run-control    # control benchmark (vllm bench serve)
scripts/bench-baseline.sh run-hengshu    # HENGSHU, same workload
scripts/bench-baseline.sh report         # one-line comparison
```

`bench/config.yaml` pins the version matrix and load parameters (model/quantization/concurrency 8–128/input-output lengths/seed 42); results land in `bench/results/{date}-{target}.json` — two consecutive runs agree within 5% on TTFT P95.

## Webhook

Set `HENGSHU_WEBHOOK_URL` for `install.result` and `terminal.blocked` events.

## Tests

```bash
cd agent && pytest tests            # 28
cd router && pytest app/tests       # 45
cd console/backend && pytest tests  # 45
cd hse && pytest app/tests          # 28
pytest scripts/tests                # 3 (bench baseline tooling)
```

## Documentation

- **User Guide**: `docs/USER_GUIDE.md` (Word edition `docs/衡枢HENGSHU-用户指南-v1.3.0.docx`, versioned in lockstep)
- License issuance: `dist/license-tool` (CLI + GUI, Ed25519 air-gapped activation)

## License & Editions

Commercial software. Base License (subscription / perpetual) + HSE engine capability packs (STD / PRO / ENT), activated offline via Ed25519-signed license bound to cluster fingerprint. Contact us for evaluation.

## Not Yet Implemented (P3)

- N-active-1-standby VIP failover (Keepalived), HA console

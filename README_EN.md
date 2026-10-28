# HENGSHU · Multi-Node LLM Inference API Load Balancer

> All streams converge; Heng (balance) divides them wisely. — 万流归一，衡以分之。

[中文](README.md) | **English**

A single OpenAI-compatible entry point (VIP :9000) that turns a fleet of heterogeneous GPU inference machines into one managed cluster: score-based scheduling + session affinity + automatic failover, with a web console (:8080), one-command node onboarding, and air-gapped offline delivery via dual-architecture tar packages.

## Why HENGSHU

Running multiple LLM instances across several GPU servers usually means fragmented endpoints, blind round-robin, broken multi-turn conversations, and manual ops. HENGSHU gives you:

- **One OpenAI-compatible endpoint** — clients keep using the standard SDK, `model=auto` or pinned
- **Load-aware scheduling, two generations** — v1 linear scoring (GPU/VRAM/queue/TTFT), v2 predicts TTFT from queue depth + KV-cache occupancy + sliding-window TTFT (GPU util demoted to admission gate); `SCHEDULER_MODE=shadow` runs both and logs divergences
- **Session affinity** — sticky routing hits instance KV cache; on failure, conversation history is replayed from Redis and rebound automatically
- **Stream-safe failover** — retry migration only before the first token; after that, clients get a structured SSE error (`upstream_interrupted`, retryable) instead of garbled half-responses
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
| `dist/agent-*.tar` | Air-gap deliverables; installer picks x86_64 / aarch64 by `uname -m` | — |

## Hardware Support Matrix

| Platform | Arch | GPU telemetry | Status |
| --- | --- | --- | --- |
| x86 + NVIDIA PCIe (L4 / RTX 6000 / L40S / H100 PCIe) | amd64 | pynvml (`--gpus all`) | covered by unit + install-path tests |
| Jetson (Orin family) | arm64 | tegrastats injection; pynvml fallback | parser unit-tested |
| DGX Spark (GB10 unified memory) | arm64 | pynvml with `/proc/meminfo` fallback | verified on real hardware |

## Quick Start (Development)

```bash
bash scripts/dev-up.sh           # console :8080 + router :9000 + fakeredis
cd console/frontend && npm run dev   # optional frontend hot reload
```

Login: `admin` / `hengshu-dev` (hash via `scripts/gen_admin_hash.py`). Multi-user roles: `viewer` (read-only) / `operator` (nodes, services, rules, tenants) / `admin` (all + users + Web terminal).

## Adding a Node

Console → Nodes → Add: node_id + IP + SSH credentials → the installer pushes the Agent container, selecting `agent-x86_64.tar` or `agent-aarch64.tar` by `uname -m`. TOFU fingerprint is recorded; cross-subnet nodes need `REDIS_ADVERTISE` set.

Build dual-arch tars: `bash scripts/build-agent-tars.sh` (Docker Desktop + buildx).

## Tenancy & Routing

- Create a tenant in the console → get an `sk-...` key; the router accepts both the admin key (`ROUTER_API_KEY`) and tenant keys.
- Over-quota QPS → 429; token usage accumulates at `hs:tenant:{id}.tokens_total`.
- Rule routing: client header `X-Type: code` (or `body.type`) rewrites the target model via console rules.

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

## License & Editions

Commercial software. Base License (subscription / perpetual) + HSE engine capability packs (STD / PRO / ENT), activated offline via Ed25519-signed license bound to cluster fingerprint. Contact us for evaluation.

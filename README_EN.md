# HENGSHU · Multi-Node LLM Inference API Load Balancer

> All streams converge; Heng (balance) divides them wisely. — 万流归一，衡以分之。

[中文](README.md) | **English**

A single OpenAI-compatible entry point (VIP :9000) that turns a fleet of heterogeneous GPU inference machines into one managed cluster: score-based scheduling + session affinity + automatic failover, with a web console (:8080), one-command node onboarding, and air-gapped offline delivery via dual-architecture tar packages.

## Why HENGSHU

Running multiple LLM instances across several GPU servers usually means fragmented endpoints, blind round-robin, broken multi-turn conversations, and manual ops. HENGSHU gives you:

- **One OpenAI-compatible endpoint** — clients keep using the standard SDK, `model=auto` or pinned
- **Load-aware scheduling** — score = 0.35·GPU util + 0.25·VRAM ratio + 0.25·queue depth + 0.15·TTFT (weights configurable)
- **Session affinity** — consistent-hashing sticky routing hits instance KV cache; on failure, conversation history is replayed from Redis and rebound automatically
- **Node lifecycle management** — SSH push-install of the Agent, heartbeat health, crash-loop detection, Web terminal with audit recording
- **HSE routing engine** (licensed STD/PRO/ENT): keyword/context signals → bge-m3 semantic routing → small-LLM judge, with route-replay decision auditing
- **Air-gapped delivery** — amd64 + arm64 tar packages; Ed25519-signed license activated offline; **production traffic is never cut on license expiry**

## Components

| Component | Role | Port |
| --- | --- | --- |
| `router/` | OpenAI-compatible gateway: scoring scheduler, sticky sessions, N-retry failover, `X-Type` rule routing, tenant keys + QPS limits + token metering | 9000 |
| `console/` | Admin console (Vue3 HUD): dashboard, nodes, Web terminal (asciinema audit), service control, tenants, rules, audit log | 8080 |
| `agent/` | Node agent: heartbeat + GPU metrics + service control (docker/process backends, spec persistence) | 9100 |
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
cd agent && pytest tests            # 15
cd router && pytest app/tests       # 10
cd console/backend && pytest tests  # 12
```

## License & Editions

Commercial software. Base License (subscription / perpetual) + HSE engine capability packs (STD / PRO / ENT), activated offline via Ed25519-signed license bound to cluster fingerprint. Contact us for evaluation.

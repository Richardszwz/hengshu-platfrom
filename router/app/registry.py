"""模型实例注册表：从 Redis 读取活实例并提供候选过滤。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from .keys import INST_PREFIX, MODEL_PREFIX


@dataclass
class Instance:
    node_id: str
    port: int
    model: str
    framework: str
    url: str                       # http://host:port
    status: str = "running"        # running | starting | stopped
    metrics: dict[str, Any] = field(default_factory=dict)
    served_model: str = ""         # 上游真实 served-model-name（转发时改写 body.model）
    tier: str = ""                 # 档位别名（HSE 路由）："" | fast | medium | strong
    kind: str = "chat"             # 服务类型：chat|embedding|image|custom（image/custom 不进对话路由池）

    @property
    def inst_id(self) -> str:
        return f"{self.node_id}:{self.port}"

    @property
    def alive(self) -> bool:
        return self.status == "running"


class Registry:
    def __init__(self, redis: aioredis.Redis):
        self.r = redis
        # Redis 降级兜底：成功读到的清单存内存快照；Redis 挂时用快照路由
        # （快照实例可能已死——由上层重试迁移兜住；全部死亡才会 502，那不是 Redis 引起的）
        self._snap: dict[str, list[Instance]] = {}
        self.degraded = False                # 最近一次读取是否走了快照

    async def _with_snapshot(self, scope: str, fetch) -> list[Instance]:
        try:
            out = await fetch()
            self._snap[scope] = out
            self.degraded = False
            return out
        except (RedisError, OSError):
            self.degraded = True
            return list(self._snap.get(scope, []))

    async def candidates(self, model: str) -> list[Instance]:
        """某模型的全部活实例（有心跳即活，TTL 由 Agent 续期）。"""
        return await self._with_snapshot(f"cand:{model}", lambda: self._candidates(model))

    async def _candidates(self, model: str) -> list[Instance]:
        members = await self.r.smembers(f"{MODEL_PREFIX}{model}")
        if not members:
            return []
        pipe = self.r.pipeline()
        for m in members:
            pipe.hgetall(f"{INST_PREFIX}{m}")
        rows = await pipe.execute()
        out: list[Instance] = []
        for m, h in zip(members, rows, strict=False):
            if not h:                       # key 过期 = 实例失联
                continue
            node_id, _, port = m.partition(":")
            out.append(Instance(
                node_id=node_id,
                port=int(port),
                model=h.get("model", model),
                framework=h.get("framework", ""),
                url=h.get("url", f"http://{node_id}:{port}"),
                status=h.get("status", "running"),
                served_model=h.get("served_model", ""),
                tier=h.get("tier", ""),
                kind=h.get("kind", "chat"),
                metrics={k: _num(v) for k, v in h.items()
                         if k.startswith("m_")},
            ))
        return [i for i in out if i.alive and i.kind in ("chat", "embedding", "")]

    async def all_instances(self, kinds: tuple[str, ...] = ("chat", "embedding", "")) -> list[Instance]:
        """对话路由池活实例（auto 模式按负载挑）。image/custom 服务只纳管不进池。"""
        return await self._with_snapshot(f"all:{','.join(kinds)}", lambda: self._all_instances(kinds))

    async def _all_instances(self, kinds: tuple[str, ...]) -> list[Instance]:
        keys = await self.r.keys(f"{INST_PREFIX}*")
        out: list[Instance] = []
        for k in keys:
            h = await self.r.hgetall(k)
            if not h:
                continue
            iid = k.removeprefix(INST_PREFIX)
            node_id, _, port = iid.partition(":")
            out.append(Instance(
                node_id=node_id, port=int(port),
                model=h.get("model", ""), framework=h.get("framework", ""),
                url=h.get("url", f"http://{node_id}:{port}"),
                status=h.get("status", "running"),
                served_model=h.get("served_model", ""),
                tier=h.get("tier", ""),
                kind=h.get("kind", "chat"),
                metrics={kk: _num(vv) for kk, vv in h.items()
                         if kk.startswith("m_")},
            ))
        return [i for i in out if i.alive and i.kind in kinds]

    async def image_instances(self, model: str = "") -> list[Instance]:
        """图像生成服务活实例（/v1/images/generations 路由池）。
        model 为空/auto/* = 不指定（全池负载选择），与 chat 路由语义一致。"""
        return await self._with_snapshot(f"img:{model}", lambda: self._image_instances(model))

    async def _image_instances(self, model: str) -> list[Instance]:
        keys = await self.r.keys(f"{INST_PREFIX}*")
        out: list[Instance] = []
        want = model if model not in ("", "auto", "*") else ""
        for k in keys:
            h = await self.r.hgetall(k)
            if not h or h.get("kind") != "image":
                continue
            if want and h.get("model") != want:
                continue
            iid = k.removeprefix(INST_PREFIX)
            node_id, _, port = iid.partition(":")
            out.append(Instance(
                node_id=node_id, port=int(port),
                model=h.get("model", ""), framework=h.get("framework", ""),
                url=h.get("url", f"http://{node_id}:{port}"),
                status=h.get("status", "running"),
                kind="image",
                metrics={kk: _num(vv) for kk, vv in h.items()
                         if kk.startswith("m_")},
            ))
        return [i for i in out if i.alive]

    async def tier_instances(self, tier: str) -> list[Instance]:
        """某档位的全部活实例（HSE tier 决策用；未分档实例不参与档位路由）。"""
        return [i for i in await self.all_instances() if i.tier == tier]

    async def all_models(self) -> list[str]:
        try:
            keys = await self.r.keys(f"{MODEL_PREFIX}*")
            return sorted(k.removeprefix(MODEL_PREFIX) for k in keys)
        except (RedisError, OSError):
            return sorted({i.model for scope in self._snap.values() for i in scope})


def _num(v: str) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0

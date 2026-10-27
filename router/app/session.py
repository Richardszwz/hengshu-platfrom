"""会话绑定与历史重放（方案书 §3.3 简化实现）。

- 同一 session_id 的后续请求优先路由到绑定实例（保 KV cache 前缀）。
- 绑定实例失联 → 从 Redis 读取历史消息随请求重放给新实例，上下文不丢。
- 会话 key 滑动过期；历史上限防止 Redis 膨胀。
- Redis 降级（T3）：所有方法捕 RedisError/OSError——挂时读返回空（不粘、无历史重放）、
  写静默丢弃；degraded 标记供调用方在响应头/日志暴露 sticky_degraded。
"""
from __future__ import annotations

import json
import logging
from typing import Any

import redis.asyncio as aioredis
from redis.exceptions import RedisError

from .config import settings
from .keys import SESS_PREFIX, SESSHIST_PREFIX

log = logging.getLogger("router.session")


class SessionStore:
    def __init__(self, redis: aioredis.Redis):
        self.r = redis
        self.degraded = False                # 最近一次操作是否降级

    def _fail(self, op: str, e: Exception):
        self.degraded = True
        log.warning("sticky_degraded: sessions.%s Redis 不可用（%s）", op, type(e).__name__)

    async def get_binding(self, session_id: str) -> tuple[str, str] | None:
        """返回 (model, bound_inst_id)；无绑定或 Redis 降级返回 None。"""
        try:
            h = await self.r.hgetall(f"{SESS_PREFIX}{session_id}")
            if not h:
                self.degraded = False
                return None
            await self.r.expire(f"{SESS_PREFIX}{session_id}", settings.session_ttl)
            await self.r.expire(f"{SESSHIST_PREFIX}{session_id}", settings.session_ttl)
            self.degraded = False
            return h.get("model", ""), h.get("bound", "")
        except (RedisError, OSError) as e:
            self._fail("get_binding", e)
            return None

    async def bind(self, session_id: str, model: str, inst_id: str) -> None:
        key = f"{SESS_PREFIX}{session_id}"
        try:
            await self.r.hset(key, mapping={"model": model, "bound": inst_id})
            await self.r.expire(key, settings.session_ttl)
            self.degraded = False
        except (RedisError, OSError) as e:
            self._fail("bind", e)

    async def append_history(self, session_id: str, messages: list[dict[str, Any]]) -> None:
        key = f"{SESSHIST_PREFIX}{session_id}"
        try:
            async with self.r.pipeline() as p:
                for msg in messages:
                    p.rpush(key, json.dumps(msg, ensure_ascii=False))
                p.ltrim(key, -settings.session_history_cap, -1)
                p.expire(key, settings.session_ttl)
                await p.execute()
            self.degraded = False
        except (RedisError, OSError) as e:
            self._fail("append_history", e)

    async def history(self, session_id: str) -> list[dict[str, Any]]:
        try:
            rows = await self.r.lrange(f"{SESSHIST_PREFIX}{session_id}", 0, -1)
            self.degraded = False
            return [json.loads(x) for x in rows]
        except (RedisError, OSError) as e:
            self._fail("history", e)
            return []

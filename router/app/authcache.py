"""进程内 LRU 鉴权缓存：Redis 不可用时租户 key / license 的兜底来源。

- 正常路径：auth_tenant 认证成功后写入；license 读取成功后写入。
- 降级路径：Redis 异常时读缓存；缓存也没有 → 鉴权失败（真没见过的 key 不能放行）。
- TTL 可配（config.auth_cache_ttl，默认 300s）；容量 512 条 LRU 逐出。
- 计时用 perf_counter（本机部分环境 time.monotonic/time.time 被冻结——进程内差分必须 perf_counter）。
"""
from __future__ import annotations

import time
from collections import OrderedDict


class AuthCache:
    def __init__(self, ttl: float = 300.0, cap: int = 512):
        self.ttl, self.cap = ttl, cap
        self._d: OrderedDict[str, tuple[float, dict]] = OrderedDict()

    def put(self, key: str, ctx: dict) -> None:
        self._d[key] = (time.perf_counter(), dict(ctx))
        self._d.move_to_end(key)
        while len(self._d) > self.cap:
            self._d.popitem(last=False)

    def get(self, key: str) -> dict | None:
        e = self._d.get(key)
        if not e:
            return None
        ts, ctx = e
        if time.perf_counter() - ts > self.ttl:
            self._d.pop(key, None)
            return None
        self._d.move_to_end(key)
        return dict(ctx)

    def clear(self) -> None:
        self._d.clear()

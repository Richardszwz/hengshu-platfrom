"""T3 Redis 降级路径：鉴权 LRU 兜底 / sticky 降级标记 / 计量 WAL 幂等补写 / 限流放行。"""
import asyncio
import os
import sys
import time
from pathlib import Path

import fakeredis.aioredis
import pytest
from redis.exceptions import ConnectionError as RedisConnError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _DeadRedis:
    """所有操作抛 ConnectionError 的假 Redis（模拟 Redis 宕机）。"""

    def __getattr__(self, name):
        async def _boom(*a, **k):
            raise RedisConnError("Connection refused")
        return _boom

    def pipeline(self):
        raise RedisConnError("Connection refused")


# ---------- AuthCache ----------

def test_authcache_lru_and_ttl():
    from app.authcache import AuthCache
    c = AuthCache(ttl=100.0, cap=3)
    c.put("a", {"v": 1})
    c.put("b", {"v": 2})
    c.put("c", {"v": 3})
    c.put("d", {"v": 4})                       # 超容量 → 逐出最老的 a
    assert c.get("a") is None
    assert c.get("b") == {"v": 2}
    # TTL 过期
    c2 = AuthCache(ttl=0.01)
    c2.put("x", {"v": 9})
    time.sleep(0.02)
    assert c2.get("x") is None


# ---------- 鉴权降级 ----------

def test_auth_degraded_uses_lru(monkeypatch):
    """Redis 挂：见过的 key 走 LRU 放行（标记 degraded）；没见过的 401 不放行。"""
    import app.main as m
    m._redis = _DeadRedis()
    m._auth_cache.clear()
    m._auth_cache.put("tok:good-key", {"tid": "t1", "tenant": "t1", "checked": True,
                                       "qps_limit": 0, "allowed_models": set()})
    ctx = asyncio.run(m.auth_tenant({"token": "good-key", "checked": False}))
    assert ctx["tid"] == "t1" and ctx["degraded"] is True
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as ei:
        asyncio.run(m.auth_tenant({"token": "never-seen", "checked": False}))
    assert ei.value.status_code == 401


def test_auth_normal_caches(monkeypatch):
    """正常路径认证成功即写缓存（降级期的种子）。"""
    import app.main as m
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    asyncio.run(r.hset("hs:tokens", "k1", "t1"))
    asyncio.run(r.hset("hs:tenant:t1", mapping={"name": "t1", "qps_limit": "0", "allowed_models": ""}))
    m._redis = r
    m._auth_cache.clear()
    ctx = asyncio.run(m.auth_tenant({"token": "k1", "checked": False}))
    assert ctx["tid"] == "t1" and "degraded" not in ctx
    assert m._auth_cache.get("tok:k1") is not None


# ---------- sticky 降级 ----------

def test_sessions_degraded_no_500():
    """Redis 挂：get_binding 返 None（不粘）、写不炸、degraded 标记真。"""
    from app.session import SessionStore
    s = SessionStore(_DeadRedis())
    assert asyncio.run(s.get_binding("sess1")) is None
    assert s.degraded is True
    asyncio.run(s.bind("sess1", "m", "N1:8100"))       # 不抛
    asyncio.run(s.append_history("sess1", [{"role": "u", "content": "x"}]))
    assert asyncio.run(s.history("sess1")) == []


# ---------- 限流降级 ----------

def test_ratelimit_degraded_passes(monkeypatch):
    import app.main as m
    m._redis = _DeadRedis()
    assert asyncio.run(m._rate_ok("t1", 1)) is True    # 挂=放行


# ---------- 计量 WAL ----------

def test_usage_wal_and_replay_idempotent(tmp_path, monkeypatch):
    """Redis 挂 → 计量落 WAL 文件；恢复后补写幂等（同 request_id 不重复计）。"""
    import app.main as m
    from app.wal import UsageWal
    wal = UsageWal(str(tmp_path / "wal.jsonl"))
    m._wal = wal

    # 阶段 1：Redis 挂，计量落 WAL
    m._redis = _DeadRedis()
    usage = {"prompt_tokens": 10, "completion_tokens": 5}
    asyncio.run(m._record_usage("t1", usage, "req-001"))
    asyncio.run(m._record_usage("t1", usage, "req-002"))
    rows = wal.pending()
    assert len(rows) == 2 and rows[0]["total"] == 15

    # 阶段 2：Redis 恢复，补写
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    m._redis = r
    applied = asyncio.run(wal.replay(r))
    assert applied == 2
    assert asyncio.run(r.hget("hs:tenant:t1", "tokens_total")) == "30"
    assert wal.pending() == []                           # 补完清空

    # 阶段 3：同一 WAL 再补一次（重放场景）→ 幂等，不重复计
    wal.append("req-001", "t1", usage)
    applied2 = asyncio.run(wal.replay(r))
    assert applied2 == 0
    assert asyncio.run(r.hget("hs:tenant:t1", "tokens_total")) == "30"


def test_usage_normal_path_no_wal(tmp_path, monkeypatch):
    """正常路径：直写 Redis，WAL 文件不创建。"""
    import app.main as m
    from app.wal import UsageWal
    wal = UsageWal(str(tmp_path / "wal2.jsonl"))
    m._wal = wal
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    m._redis = r
    asyncio.run(m._record_usage("t1", {"prompt_tokens": 3, "completion_tokens": 2}, "req-100"))
    assert asyncio.run(r.hget("hs:tenant:t1", "tokens_total")) == "5"
    assert not os.path.exists(wal.path) or wal.pending() == []


# ---------- registry 快照 ----------

def test_registry_snapshot_fallback():
    """Redis 挂：实例清单用上次成功的快照，degraded=True。"""
    from app.registry import Registry
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def seed():
        await r.hset("hs:inst:N1:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n1:8100",
            "status": "running", "kind": "chat"})
        await r.sadd("hs:model:Qwen3-8B", "N1:8100")
    asyncio.run(seed())
    reg = Registry(r)
    live = asyncio.run(reg.all_instances())
    assert len(live) == 1 and reg.degraded is False

    reg.r = _DeadRedis()                                 # 拔网线
    snap = asyncio.run(reg.all_instances())
    assert len(snap) == 1 and snap[0].inst_id == "N1:8100"
    assert reg.degraded is True

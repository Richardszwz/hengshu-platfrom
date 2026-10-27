"""T4 限流维度与计量口径：TPM/并发/QPS 三维 429 + tokens 拆分与旧字段兼容。"""
import asyncio
import json
import sys
from pathlib import Path

import fakeredis.aioredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _setup(m, monkeypatch, **tenant_fields):
    from app.registry import Registry
    from app.session import SessionStore
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def seed():
        await r.hset("hs:inst:N1:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n1:8100",
            "status": "running", "kind": "chat", "m_queue": "0"})
        await r.sadd("hs:model:Qwen3-8B", "N1:8100")
        await r.hset("hs:tokens", "k1", "t1")
        mapping = {"name": "t1", "qps_limit": "0", "allowed_models": ""}
        mapping.update({k: str(v) for k, v in tenant_fields.items()})
        await r.hset("hs:tenant:t1", mapping=mapping)
    asyncio.run(seed())
    m._redis = r
    m.registry = Registry(r)
    m.sessions = SessionStore(r)
    m._caps_cache = (0.0, set())
    async def no_hse(messages): return None, None
    monkeypatch.setattr(m, "hse_decide", no_hse)
    return r


class _Req:
    base_url = "http://test:9000/"


def _chat(m, ctx=None):
    return m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                  _Req(), x_session_id=None, x_type=None,
                  ctx=ctx or {"tid": "t1", "tenant": "t1", "checked": True,
                              "qps_limit": 0, "allowed_models": set(),
                              "tpm_limit": 0, "concurrency_limit": 0})


def test_tpm_exceeded_429(monkeypatch):
    """TPM 超限：429 + dimension=tpm + retry_after 正数。"""
    import app.main as m
    _setup(m, monkeypatch, tpm_limit=10)
    # 先塞满窗口
    asyncio.run(m._tpm_record("t1", 100))
    from fastapi import HTTPException
    ctx = {"tid": "t1", "tenant": "t1", "checked": True, "qps_limit": 0,
           "allowed_models": set(), "tpm_limit": 10, "concurrency_limit": 0}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hello world"}], stream=False),
                           _Req(), x_session_id=None, x_type=None, ctx=ctx))
    assert ei.value.status_code == 429
    d = ei.value.detail
    assert d["dimension"] == "tpm" and d["type"] == "rate_limit" and d["retry_after"] > 0


def test_concurrency_exceeded_429(monkeypatch):
    """并发超限：429 + dimension=concurrency。"""
    import app.main as m
    r = _setup(m, monkeypatch, concurrency_limit=1)
    asyncio.run(m._conc_acquire("t1", 1))        # 占掉唯一的坑
    from fastapi import HTTPException
    ctx = {"tid": "t1", "tenant": "t1", "checked": True, "qps_limit": 0,
           "allowed_models": set(), "tpm_limit": 0, "concurrency_limit": 1}
    with pytest.raises(HTTPException) as ei:
        asyncio.run(m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                           _Req(), x_session_id=None, x_type=None, ctx=ctx))
    assert ei.value.status_code == 429
    assert ei.value.detail["dimension"] == "concurrency"
    # 占位的坑还在（未泄漏释放）
    assert asyncio.run(r.get("hs:conc:t1")) == "1"
    asyncio.run(m._conc_release("t1"))


def test_qps_still_works(monkeypatch):
    """QPS 第三维可选仍生效：旧租户已设值继续限。"""
    import app.main as m
    _setup(m, monkeypatch, qps_limit=1)
    ctx = {"tid": "t1", "tenant": "t1", "checked": True, "qps_limit": 1,
           "allowed_models": set(), "tpm_limit": 0, "concurrency_limit": 0}

    async def fake_proxy(inst, payload, stream):
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 2, "completion_tokens": 3}})
    monkeypatch.setattr(m, "_proxy", fake_proxy)
    asyncio.run(_chat(m, ctx))                   # 第 1 次过（占满 1/s 窗口）
    from fastapi import HTTPException
    ctx2 = dict(ctx)
    with pytest.raises(HTTPException) as ei:
        asyncio.run(m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                           _Req(), x_session_id=None, x_type=None, ctx=ctx2))
    assert ei.value.status_code == 429 and ei.value.detail["dimension"] == "qps"


def test_usage_split_and_legacy_compat(monkeypatch):
    """计量拆分：tokens_in/out_total 新增 + tokens_total 旧字段=in+out 兼容。"""
    import app.main as m
    r = _setup(m, monkeypatch)

    async def fake_proxy(inst, payload, stream):
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 7, "completion_tokens": 13}})
    monkeypatch.setattr(m, "_proxy", fake_proxy)
    resp = asyncio.run(_chat(m))
    assert resp.status_code == 200
    h = asyncio.run(r.hgetall("hs:tenant:t1"))
    assert h["tokens_in_total"] == "7"
    assert h["tokens_out_total"] == "13"
    assert h["tokens_total"] == "20"             # 旧字段 = in+out


def test_concurrency_released_after_request(monkeypatch):
    """并发释位：请求完成后计数回落（防泄漏）。"""
    import app.main as m
    r = _setup(m, monkeypatch, concurrency_limit=5)

    async def fake_proxy(inst, payload, stream):
        # 请求进行中并发=1
        assert (await r.get("hs:conc:t1")) == "1"
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    monkeypatch.setattr(m, "_proxy", fake_proxy)
    ctx = {"tid": "t1", "tenant": "t1", "checked": True, "qps_limit": 0,
           "allowed_models": set(), "tpm_limit": 0, "concurrency_limit": 5}
    asyncio.run(m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                       _Req(), x_session_id=None, x_type=None, ctx=ctx))
    assert (asyncio.run(r.get("hs:conc:t1")) or "0") == "0"     # 完成即释放


def test_tpm_recorded_after_request(monkeypatch):
    """TPM 滞后计量：完成后窗口内可见。"""
    import app.main as m
    r = _setup(m, monkeypatch, tpm_limit=100000)

    async def fake_proxy(inst, payload, stream):
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 30, "completion_tokens": 20}})
    monkeypatch.setattr(m, "_proxy", fake_proxy)
    ctx = {"tid": "t1", "tenant": "t1", "checked": True, "qps_limit": 0,
           "allowed_models": set(), "tpm_limit": 100000, "concurrency_limit": 0}
    asyncio.run(m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                       _Req(), x_session_id=None, x_type=None, ctx=ctx))
    members = asyncio.run(r.zrange("hs:tpm:t1", 0, -1))
    assert len(members) == 1 and members[0].endswith(":50")     # 30+20

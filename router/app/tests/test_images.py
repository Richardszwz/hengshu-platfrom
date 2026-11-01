"""图像生成服务路由测试：kind=image 实例池 + /v1/images/generations 直通。"""
import asyncio
import json
import sys
from pathlib import Path

import fakeredis.aioredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _seed(r):
    async def go():
        # chat 实例
        await r.hset("hs:inst:N1:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n1:8100",
            "status": "running", "kind": "chat", "m_queue": "0"})
        await r.sadd("hs:model:Qwen3-8B", "N1:8100")
        # image 实例
        await r.hset("hs:inst:N2:8200", mapping={
            "model": "Qwen-Image", "framework": "custom", "url": "http://n2:8200",
            "status": "running", "kind": "image", "m_queue": "0"})
        await r.sadd("hs:model:Qwen-Image", "N2:8200")
        # custom 实例（只纳管）
        await r.hset("hs:inst:N3:8300", mapping={
            "model": "my-svc", "framework": "custom", "url": "http://n3:8300",
            "status": "running", "kind": "custom", "m_queue": "0"})
        await r.sadd("hs:model:my-svc", "N3:8300")
    asyncio.run(go())


def test_kind_pool_separation():
    from app.registry import Registry
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _seed(r)
    reg = Registry(r)

    async def go():
        chat_pool = await reg.all_instances()
        assert {i.inst_id for i in chat_pool} == {"N1:8100"}          # image/custom 不进对话池
        assert [i.inst_id for i in await reg.candidates("Qwen-Image")] == []  # 指定名也不进
        imgs = await reg.image_instances()
        assert [i.inst_id for i in imgs] == ["N2:8200"]
        assert [i.inst_id for i in await reg.image_instances("Qwen-Image")] == ["N2:8200"]
        # auto/*/空 同义：不指定模型 → 全图像池（workbuddy 填 auto 也必须路由）
        assert [i.inst_id for i in await reg.image_instances("auto")] == ["N2:8200"]
        assert [i.inst_id for i in await reg.image_instances("*")] == ["N2:8200"]
        assert await reg.image_instances("no-such") == []
    asyncio.run(go())


def test_images_endpoint_route(monkeypatch):
    """图像端点：选中 image 实例并直通（直接调端点函数，绕过 startup）。"""
    import app.main as m
    from app.registry import Registry

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _seed(r)
    asyncio.run(r.hset("hs:tokens", "k1", "t1"))
    asyncio.run(r.hset("hs:tenant:t1", mapping={"name": "t1", "qps_limit": "0", "allowed_models": ""}))
    # 图像路由为 PRO/ENT 能力：种 PRO license（router 只读不验签，console 激活时已验）
    asyncio.run(r.set("hs:license:file", json.dumps({"engine": {"edition": "PRO", "caps": []}})))
    m._redis = r
    m.registry = Registry(r)
    m._caps_cache = (0.0, set())   # 清 60s 能力缓存，防跨测试污染

    class _Resp:
        status_code = 200

        def json(self):
            return {"created": 1, "data": [{"b64_json": "xx"}]}

    class _FakeClient:
        def __init__(self, *a, **k): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False

        async def post(self, url, json=None):
            assert url == "http://n2:8200/v1/images/generations"
            assert json["prompt"] == "一只猫"
            return _Resp()

    monkeypatch.setattr(m.httpx, "AsyncClient", _FakeClient)

    async def go():
        return await m.images(m.ImageReq(model="Qwen-Image", prompt="一只猫"),
                              {"token": "k1", "checked": False})
    resp = asyncio.run(go())
    body = json.loads(resp.body)
    assert body["instance"] == "N2:8200"


def test_images_403_when_whitelist_excludes(monkeypatch):
    from fastapi import HTTPException

    import app.main as m
    from app.registry import Registry

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _seed(r)
    asyncio.run(r.hset("hs:tokens", "k1", "t1"))
    asyncio.run(r.hset("hs:tenant:t1", mapping={
        "name": "t1", "qps_limit": "0", "allowed_models": "Qwen3-8B"}))
    asyncio.run(r.set("hs:license:file", json.dumps({"engine": {"edition": "PRO", "caps": []}})))
    m._redis = r
    m.registry = Registry(r)
    m._caps_cache = (0.0, set())

    async def go():
        await m.images(m.ImageReq(model="Qwen-Image", prompt="x"),
                       {"token": "k1", "checked": False})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(go())
    assert ei.value.status_code == 503  # 白名单过滤后无图像实例


def test_images_403_on_std_license(monkeypatch):
    """STD 档位：图像路由端点直接 403（图像路由为 PRO/ENT 能力）。"""
    from fastapi import HTTPException

    import app.main as m
    from app.registry import Registry

    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _seed(r)
    asyncio.run(r.hset("hs:tokens", "k1", "t1"))
    asyncio.run(r.hset("hs:tenant:t1", mapping={"name": "t1", "qps_limit": "0", "allowed_models": ""}))
    asyncio.run(r.set("hs:license:file", json.dumps({"engine": {"edition": "STD", "caps": []}})))
    m._redis = r
    m.registry = Registry(r)
    m._caps_cache = (0.0, set())

    async def go():
        await m.images(m.ImageReq(model="auto", prompt="x"), {"token": "k1", "checked": False})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(go())
    assert ei.value.status_code == 403
    assert "PRO/ENT" in ei.value.detail


def test_clean_prompt_strips_injected_tags():
    """WorkBuddy 注入的 <system-reminder>/<craft_mode> 块被剥掉，真实提示词保留。"""
    import app.main as m
    dirty = ('<system-reminder data-role="user-context">You are in craft_mode. '
             'blah blah</system-reminder>帮我生成一张图片：橘猫<craft_mode>x</craft_mode>')
    assert m._clean_prompt(dirty) == "帮我生成一张图片：橘猫"
    # 普通文本不动
    assert m._clean_prompt("画一只猫（橘色）") == "画一只猫（橘色）"


def test_md_alt_sanitizes_brackets():
    """alt 文本的方括号/括号被替换（markdown 图片语法保护）。"""
    import app.main as m
    assert "[" not in m._md_alt("a[b](c)")
    assert "(" not in m._md_alt("a[b](c)")


def test_clean_prompt_strips_user_query_tag():
    """第三种注入标签 <user-query>（17:24 实录）也被剥；嵌套块迭代剥净。"""
    import app.main as m
    assert m._clean_prompt("<user-query>帮我生成一张图片：橘猫</user-query>") == "帮我生成一张图片：橘猫"
    # 非垃圾标签只剥标记、内容保留
    assert m._clean_prompt("<a><b>x</b>画个猫</a>") == "x 画个猫"
    # 垃圾块整块剥
    assert m._clean_prompt("<system-reminder>垃圾</system-reminder>画猫") == "画猫"
    assert m._clean_prompt("画一只猫") == "画一只猫"


def test_image_model_fallback_503_no_fake(monkeypatch):
    """图像模型目标+图像池空 → 503 不回退文本池（防文本模型伪造生图结果）。"""
    import asyncio

    import fakeredis.aioredis

    import app.main as m
    from app.registry import Registry
    from app.session import SessionStore
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def seed():
        await r.hset("hs:inst:N1:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n1:8100",
            "status": "running", "kind": "chat", "m_queue": "0"})
        await r.sadd("hs:model:Qwen3-8B", "N1:8100")
        await r.hset("hs:svcspec:S1:Qwen-Image-2.1", mapping={"kind": "image"})
    asyncio.run(seed())
    m._redis = r
    m.registry = Registry(r)
    m.sessions = SessionStore(r)
    m._caps_cache = (0.0, {"image_route"})

    async def hse_decide_image(messages):
        return "Qwen-Image-2.1", None
    monkeypatch.setattr(m, "hse_decide", hse_decide_image)

    import pytest
    with pytest.raises(m.HTTPException) as ei:
        asyncio.run(m.chat(m.ChatReq(model="auto",
                                     messages=[{"role": "user", "content": "生成一张图片：猫"}]),
                           type("R", (), {"base_url": "http://t/"})(),
                           x_session_id=None, x_type=None,
                           ctx={"tid": "", "tenant": "admin", "checked": True, "qps_limit": 0}))
    assert ei.value.status_code == 503
    assert "伪造" in str(ei.value.detail)

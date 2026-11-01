"""规则路由解析单测：X-Type/body.type → hs:rules 映射改写目标模型。"""
from __future__ import annotations

import asyncio

import fakeredis.aioredis

from app import main


def test_resolve_model_by_rule():
    async def run():
        fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        main._redis = fake
        await fake.hset("hs:rules", "code", "Qwen3-Coder-30B")
        assert await main.resolve_model("Qwen3-8B", "code") == "Qwen3-Coder-30B"
    asyncio.run(run())


def test_resolve_model_miss_falls_back():
    async def run():
        fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        main._redis = fake
        assert await main.resolve_model("Qwen3-8B", "unknown-type") == "Qwen3-8B"
        assert await main.resolve_model("Qwen3-8B", None) == "Qwen3-8B"
    asyncio.run(run())


def test_hse_decided_model_offline_falls_back_with_event(monkeypatch):
    """HSE 决策模型无在线实例 → 回退全池 + 事件流 WARN 留痕（决策≠落点必须可见）。"""
    import json

    from app.registry import Registry
    from app.session import SessionStore
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def seed():
        await r.hset("hs:inst:N1:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n1:8100",
            "status": "running", "kind": "chat", "m_queue": "0"})
        await r.sadd("hs:model:Qwen3-8B", "N1:8100")
        await r.hset("hs:tokens", "k1", "t1")
        await r.hset("hs:tenant:t1", mapping={"name": "t1", "qps_limit": "0", "allowed_models": ""})
    asyncio.run(seed())
    main._redis = r
    main.registry = Registry(r)
    main.sessions = SessionStore(r)
    main._caps_cache = (0.0, set())

    # HSE 决策到不在线的 27B
    async def hse_decide_offline(messages):
        return "Qwen3-27B-Offline", None
    monkeypatch.setattr(main, "hse_decide", hse_decide_offline)

    async def fake_proxy(inst, payload, stream):
        assert inst.model == "Qwen3-8B"          # 实际落点是全池里的 8B
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    monkeypatch.setattr(main, "_proxy", fake_proxy)

    class _R:
        base_url = "http://test:9000/"

    async def go():
        return await main.chat(
            main.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
            _R(), x_session_id=None, x_type=None,
            ctx={"tid": "t1", "tenant": "t1", "checked": True, "qps_limit": 0, "allowed_models": set()})
    resp = asyncio.run(go())
    body = json.loads(resp.body)
    assert body["instance"] == "N1:8100"          # 回退成功落到 8B
    events = asyncio.run(r.lrange("hs:events", 0, -1))
    hit = [json.loads(e) for e in events if "回退全池" in json.loads(e).get("msg", "")]
    assert hit and hit[0]["level"] == "WARN"
    assert "Qwen3-27B-Offline" in hit[0]["msg"]   # 事件里点名决策目标


def test_tenant_auth_and_rate_limit() -> None:
    """租户 key：hs:tokens 反查 → 限额校验 → 滑动窗口 429；token 计量落 hs:tenant:*.tokens_total。"""
    async def run():
        fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        main._redis = fake
        await fake.hset("hs:tokens", "sk-tenant-abc", "t1")
        await fake.hset("hs:tenant:t1", mapping={
            "name": "团队甲", "qps_limit": "2", "tokens_total": "0"})

        # 认证通过 + 限额读取
        ctx = await main.auth_tenant({"token": "sk-tenant-abc", "checked": False})
        assert ctx["tid"] == "t1" and ctx["qps_limit"] == 2
        # 未知 key → 401
        try:
            await main.auth_tenant({"token": "sk-wrong", "checked": False})
            raise AssertionError("should 401")
        except main.HTTPException as e:
            assert e.status_code == 401
        # 滑动窗口：limit=2 → 第 3 次超限
        assert await main._rate_ok("t1", 2) is True
        assert await main._rate_ok("t1", 2) is True
        assert await main._rate_ok("t1", 2) is False
        # 计量
        await main._record_usage("t1", {"prompt_tokens": 11, "completion_tokens": 22})
        assert int(await fake.hget("hs:tenant:t1", "tokens_total")) == 33
        await main._record_usage("", {"prompt_tokens": 5})  # admin 通道不落计量
        assert int(await fake.hget("hs:tenant:t1", "tokens_total")) == 33
        # 1 秒窗过期后放行（把时间戳往前拨）
        await fake.delete("hs:rl:t1")
        assert await main._rate_ok("t1", 2) is True
    asyncio.run(run())


def test_auto_model_pool():
    """不指定模型：all_instances 汇总全池活实例；crashing/stopped 被过滤。"""
    async def run():
        fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        main._redis = fake
        from app.registry import Registry
        reg = Registry(fake)
        await fake.hset("hs:inst:N1:8100", mapping={
            "model": "A", "status": "running", "url": "http://n1:8100",
            "served_model": "A-real"})
        await fake.hset("hs:inst:N2:8100", mapping={
            "model": "B", "status": "crashing", "url": "http://n2:8100"})
        insts = await reg.all_instances()
        assert len(insts) == 1 and insts[0].model == "A" and insts[0].served_model == "A-real"
    asyncio.run(run())


def test_resolve_model_auto_with_rule():
    """auto + 规则命中 → 规则模型；auto 无规则 → 保持 auto（走全池）。"""
    async def run():
        fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        main._redis = fake
        await fake.hset("hs:rules", "code", "Qwen3-Coder-30B")
        assert await main.resolve_model("auto", "code") == "Qwen3-Coder-30B"
        assert await main.resolve_model("auto", None) == "auto"
        assert await main.resolve_model("auto", "unknown") == "auto"
    asyncio.run(run())


def test_route_prompt_short_ack_inherits():
    """多轮路由连续性：「要的」等短确认消息继承历史中最近的实质提问。"""
    import app.main as m
    msgs = [
        {"role": "user", "content": "帮我写个Jetson调用摄像头的代码"},
        {"role": "assistant", "content": "好的，这是代码…需要我帮你添加特定功能吗？"},
        {"role": "user", "content": "要的"},
    ]
    prompt, inherited = m._route_prompt(msgs)
    assert inherited is True
    assert "Jetson" in prompt                       # 继承到上一轮的实质提问


def test_route_prompt_normal_message_no_inherit():
    """实质提问直接用自身，不触发继承。"""
    import app.main as m
    msgs = [{"role": "user", "content": "写个排序算法"},
            {"role": "user", "content": "再讲讲原理"}]
    prompt, inherited = m._route_prompt(msgs)
    assert inherited is False and prompt == "再讲讲原理"


def test_route_prompt_ack_without_history():
    """首轮就是「要的」（无历史可继承）→ 原样返回，不炸。"""
    import app.main as m
    prompt, inherited = m._route_prompt([{"role": "user", "content": "要的"}])
    assert inherited is False and prompt == "要的"


def test_short_ack_patterns():
    import app.main as m
    for t in ("要的", "好", "好的。", "嗯", "继续", "ok", "yes", "改一下", "就这样",
              "重新输出", "再来一遍", "重写", "重说", "复述", "换一个", "再试一次", "重新生成"):
        assert m._is_short_ack(t), t
    for t in ("帮我写个代码", "要的就是这个效果，帮我扩展一下", "继续讲第三章的内容并举例",
              "重新设计一个架构", "重写一篇关于Jetson的教程"):
        assert not m._is_short_ack(t), t

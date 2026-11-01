"""T1 流式重试边界：首 token 前可迁移（不重复下发）/ 首 token 后断流发结构化 error / 非流式不变。"""
import asyncio
import json
import sys
from pathlib import Path

import fakeredis.aioredis
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class _FakeSSE:
    """假上游流：可控 chunk 序列 + 可选中途抛错。模拟 _SSE 接口（head/first_token_sent/迭代）。"""

    def __init__(self, chunks, fail_at: int = -1):
        self.chunks = chunks
        self.fail_at = fail_at
        self.first_token_sent = False
        self.head = chunks[0] + "\n" if chunks else ""

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for i, c in enumerate(self.chunks[1:], start=1):   # head 已被转发器先吐
            if i == self.fail_at:
                raise httpx.ReadError("simulated upstream death")
            yield c + "\n"


def _setup(m, monkeypatch):
    """fakeredis + 两 chat 实例 + 关掉 HSE。"""
    from app.registry import Registry
    from app.session import SessionStore
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def seed():
        await r.hset("hs:inst:N1:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n1:8100",
            "status": "running", "kind": "chat", "m_queue": "0"})
        await r.sadd("hs:model:Qwen3-8B", "N1:8100")
        await r.hset("hs:inst:N2:8100", mapping={
            "model": "Qwen3-8B", "framework": "vllm", "url": "http://n2:8100",
            "status": "running", "kind": "chat", "m_queue": "0"})
        await r.sadd("hs:model:Qwen3-8B", "N2:8100")
        await r.hset("hs:tokens", "k1", "t1")
        await r.hset("hs:tenant:t1", mapping={"name": "t1", "qps_limit": "0", "allowed_models": ""})
    asyncio.run(seed())
    m._redis = r
    m.registry = Registry(r)
    m.sessions = SessionStore(r)
    m._caps_cache = (0.0, set())
    async def no_hse(messages): return None, None
    monkeypatch.setattr(m, "hse_decide", no_hse)


def _collect_stream(resp):
    async def go():
        out = []
        async for chunk in resp.body_iterator:
            out.append(chunk)
        return "".join(out)
    return asyncio.run(go())


def test_stream_retry_before_first_token(monkeypatch):
    """首 token 前上游挂 → 迁移到下一实例，客户端收到完整流且无重复字节。"""
    import app.main as m
    _setup(m, monkeypatch)

    calls = []
    good = _FakeSSE(['data: {"choices":[{"delta":{"role":"assistant"}}]}',
                     'data: {"choices":[{"delta":{"content":"你好"}}]}',
                     'data: [DONE]'])

    async def fake_proxy(inst, payload, stream):
        calls.append(inst.inst_id)
        if len(calls) == 1:
            raise httpx.ConnectError("n1 refused")   # 首 token 前的失败
        return good
    monkeypatch.setattr(m, "_proxy", fake_proxy)

    async def go():
        return await m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=True),
                            _fake_request(), x_session_id=None, x_type=None, ctx={"tid": "t1", "tenant": "t1", "checked": True,
                                                  "qps_limit": 0, "allowed_models": set()})
    resp = asyncio.run(go())
    body = _collect_stream(resp)
    assert len(calls) == 2                       # 迁移发生
    assert body.count('你好') == 1               # 无重复下发
    assert '"hengshu_meta"' in body              # footer 在
    assert calls[0] != calls[1]


def test_stream_interrupt_after_first_token(monkeypatch):
    """首 token 后上游断 → 禁止迁移，客户端收到结构化 SSE error + [DONE] 正常关闭。"""
    import app.main as m
    _setup(m, monkeypatch)

    calls = []
    broken = _FakeSSE(['data: {"choices":[{"delta":{"role":"assistant"}}]}',
                       'data: {"choices":[{"delta":{"content":"半"}}]}',
                       'data: {"choices":[{"delta":{"content":"截"}}]}'],
                      fail_at=2)                 # 吐出「半」后在「截」处断流

    async def fake_proxy(inst, payload, stream):
        calls.append(inst.inst_id)
        broken.first_token_sent = True           # read_head 已标记
        return broken
    monkeypatch.setattr(m, "_proxy", fake_proxy)

    async def go():
        return await m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=True),
                            _fake_request(), x_session_id=None, x_type=None, ctx={"tid": "t1", "tenant": "t1", "checked": True,
                                                  "qps_limit": 0, "allowed_models": set()})
    resp = asyncio.run(go())
    body = _collect_stream(resp)
    assert len(calls) == 1                       # 未迁移
    assert '"半"' in body                        # 已发内容保留
    assert '"type": "upstream_interrupted"' in body.replace("\\", "") or 'upstream_interrupted' in body
    assert '"retryable": true' in body or '"retryable":true' in body
    assert "data: [DONE]" in body                # 正常关闭


def test_nonstream_retry_unchanged(monkeypatch):
    """非流式重试行为不变：第一次失败迁移，第二次返回完整 JSON。"""
    import app.main as m
    _setup(m, monkeypatch)

    calls = []

    async def fake_proxy(inst, payload, stream):
        calls.append(inst.inst_id)
        if len(calls) == 1:
            raise httpx.ConnectError("n1 refused")
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}})
    monkeypatch.setattr(m, "_proxy", fake_proxy)

    async def go():
        return await m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                            _fake_request(), x_session_id=None, x_type=None, ctx={"tid": "t1", "tenant": "t1", "checked": True,
                                                  "qps_limit": 0, "allowed_models": set()})
    resp = asyncio.run(go())
    body = json.loads(resp.body)
    assert len(calls) == 2
    assert body["choices"][0]["message"]["content"] == "OK"
    assert "session_id" in body and "instance" in body


def _fake_request():
    class _R:
        base_url = "http://test:9000/"
    return _R()


def test_proxy_cleans_client_on_head_failure(monkeypatch):
    """预读失败（首 token 前）必须关 client——回归防连接泄漏（压测下 fd 耗尽的那种 bug）。"""
    import app.main as m
    closed = []

    class _TrackSSE:
        def __init__(self, *a, **k):
            self.head = ""
            self.first_token_sent = False
        async def read_head(self):
            raise httpx.ConnectError("refused at head")
        async def aclose(self):
            closed.append(1)

    monkeypatch.setattr(m, "_SSE", _TrackSSE)
    inst = m.Instance(node_id="N1", port=8100, model="m", framework="vllm",
                      url="http://n1:8100", status="running", metrics={})
    with pytest.raises(httpx.ConnectError):
        asyncio.run(m._proxy(inst, {"model": "m", "messages": []}, stream=True))
    assert closed == [1]                       # aclose 被调，连接清理


def test_proxy_nonstream_closes_client(monkeypatch):
    """非流式用完即关 client（此前每请求泄漏一个 AsyncClient）。"""
    import app.main as m
    closed = []
    real_client = m.httpx.AsyncClient

    class _TrackClient(real_client):
        async def __aexit__(self, *a):
            closed.append(1)
            return await super().__aexit__(*a)
        async def post(self, url, json=None):
            class _R:
                text = '{"ok": 1}'
                def raise_for_status(self): pass
            return _R()

    monkeypatch.setattr(m.httpx, "AsyncClient", _TrackClient)
    inst = m.Instance(node_id="N1", port=8100, model="m", framework="vllm",
                      url="http://n1:8100", status="running", metrics={})
    out = asyncio.run(m._proxy(inst, {"model": "m"}, stream=False))
    assert out == '{"ok": 1}'
    assert closed == [1]


def test_upstream_4xx_passthrough(monkeypatch):
    """上游 4xx（上下文超长/参数错）= 客户端错误：不重试不 502，原样透传状态码+错误体。"""
    import app.main as m
    _setup(m, monkeypatch)

    calls = []

    def _mk_status_err(code: int, body: dict):
        req = httpx.Request("POST", "http://n1:8100/v1/chat/completions")
        resp = httpx.Response(code, json=body, request=req)
        return httpx.HTTPStatusError("bad", request=req, response=resp)

    err_body = {"error": {"message": "maximum context length is 32768 tokens",
                          "type": "BadRequestError", "code": 400}}

    async def fake_proxy(inst, payload, stream):
        calls.append(inst.inst_id)
        raise _mk_status_err(400, err_body)
    monkeypatch.setattr(m, "_proxy", fake_proxy)

    async def go():
        return await m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                            _fake_request(), x_session_id=None, x_type=None,
                            ctx={"tid": "t1", "tenant": "t1", "checked": True,
                                 "qps_limit": 0, "allowed_models": set()})
    resp = asyncio.run(go())
    assert resp.status_code == 400                    # 透传 400 而非 502
    assert len(calls) == 1                            # 不重试
    assert "maximum context length" in resp.body.decode()


def test_upstream_5xx_still_retries(monkeypatch):
    """上游 5xx 仍是实例故障 → 正常重试迁移（不受 4xx 透传影响）。"""
    import app.main as m
    _setup(m, monkeypatch)

    calls = []

    def _mk_500():
        req = httpx.Request("POST", "http://n1:8100/v1/chat/completions")
        resp = httpx.Response(500, text="boom", request=req)
        return httpx.HTTPStatusError("srv", request=req, response=resp)

    async def fake_proxy(inst, payload, stream):
        calls.append(inst.inst_id)
        if len(calls) == 1:
            raise _mk_500()
        return json.dumps({"choices": [{"message": {"content": "OK"}}],
                           "usage": {"prompt_tokens": 1, "completion_tokens": 1}})
    monkeypatch.setattr(m, "_proxy", fake_proxy)

    async def go():
        return await m.chat(m.ChatReq(model="auto", messages=[{"role": "user", "content": "hi"}], stream=False),
                            _fake_request(), x_session_id=None, x_type=None,
                            ctx={"tid": "t1", "tenant": "t1", "checked": True,
                                 "qps_limit": 0, "allowed_models": set()})
    resp = asyncio.run(go())
    assert len(calls) == 2                            # 迁移发生
    assert json.loads(resp.body)["choices"][0]["message"]["content"] == "OK"

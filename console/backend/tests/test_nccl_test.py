"""NCCL 测试 API：单点编排模式（自定义命令只在 master 执行）+ 默认逐节点路径。"""
import asyncio
import json
from typing import ClassVar

import fakeredis.aioredis
from app.api import nodes as nodes_api


def _run(coro):
    return asyncio.run(coro)


async def _seed(r):
    for nid, host, ip in (("X1", "192.168.66.38", "10.0.0.1"),
                          ("X2", "192.168.161.103", "10.0.0.2")):
        await r.hset(f"hs:node:{nid}", mapping={
            "nics": json.dumps([{"name": "eth0", "ip": ip, "up": True}])})
        await r.hset(f"hs:conn:{nid}", mapping={"host": host, "username": "u"})


class _Resp:
    def __init__(self, payload):
        self._p = payload

    def json(self):
        return self._p


class _FakeClient:
    """记录 post 调用；master 返回带带宽行的 tail。"""
    calls: ClassVar[list] = []

    def __init__(self, *a, **k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def post(self, url, json=None):
        type(self).calls.append((url, json))
        return _Resp({"ok": True, "tail": ["some log", "Avg bus bandwidth: 91.2 GBps"]})


def test_single_cmd_runs_master_only(monkeypatch):
    """自定义命令 → 只对 master 发一次 HTTP；其余节点 skipped；带宽被提取。"""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _run(_seed(r))
    _FakeClient.calls = []
    monkeypatch.setattr(nodes_api.httpx, "AsyncClient", _FakeClient)

    req = nodes_api.NcclTestIn(nodes=["X1", "X2"], nics={"X1": "eth0", "X2": "eth0"},
                               cmd="mpirun -np 2 -H 10.0.0.1,10.0.0.2 all_reduce_perf")
    out = _run(nodes_api.nccl_test(req, r))
    assert out["single_cmd"] is True and out["ok"] is True
    assert out["master"] == "X1" and out["master_ip"] == "10.0.0.1"
    assert len(_FakeClient.calls) == 1                       # 只调 master
    assert _FakeClient.calls[0][0] == "http://192.168.66.38:9100/nccl-test"
    assert _FakeClient.calls[0][1]["rank"] == 0 and _FakeClient.calls[0][1]["world"] == 2
    assert out["bandwidth"] == "Avg bus bandwidth: 91.2 GBps"
    assert out["results"][0]["node"] == "X1"
    assert out["results"][1]["skipped"] is True              # X2 由 master 编排


def test_single_cmd_master_failure(monkeypatch):
    """master 侧执行失败 → ok=False，错误进 tail，不炸。"""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _run(_seed(r))

    class _FailClient(_FakeClient):
        async def post(self, url, json=None):
            raise ConnectionError("refused")

    monkeypatch.setattr(nodes_api.httpx, "AsyncClient", _FailClient)
    req = nodes_api.NcclTestIn(nodes=["X1", "X2"], nics={"X1": "eth0", "X2": "eth0"},
                               cmd="mpirun ...")
    out = _run(nodes_api.nccl_test(req, r))
    assert out["ok"] is False
    assert "refused" in out["results"][0]["tail"][0]


def test_default_mode_untouched(monkeypatch):
    """留空 cmd → 原路径：每节点各发一次（rank 递增），无 single_cmd 标记。"""
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    _run(_seed(r))
    _FakeClient.calls = []
    monkeypatch.setattr(nodes_api.httpx, "AsyncClient", _FakeClient)

    req = nodes_api.NcclTestIn(nodes=["X1", "X2"], nics={"X1": "eth0", "X2": "eth0"})
    out = _run(nodes_api.nccl_test(req, r))
    assert "single_cmd" not in out
    assert len(_FakeClient.calls) == 2
    ranks = sorted(c[1]["rank"] for c in _FakeClient.calls)
    assert ranks == [0, 1]

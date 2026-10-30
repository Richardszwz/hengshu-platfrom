"""镜像跨节点拷贝：ensure_image 选源逻辑 + copy 流异常路径。"""
import asyncio
import time
from unittest.mock import AsyncMock, patch

import pytest
from app import model_dist


class _R:
    def __init__(self):
        self.kv = {}
        self.hashes = {}
        self.lists = []

    async def get(self, k): return self.kv.get(k)
    async def keys(self, pat):
        import fnmatch
        return [k for k in list(self.hashes) + list(self.kv) if fnmatch.fnmatch(k, pat)]

    async def hgetall(self, k): return self.hashes.get(k, {})

    async def hget(self, k, f): return self.hashes.get(k, {}).get(f)

    def pipeline(self):
        class _P:
            def rpush(self, *a): return self
            def ltrim(self, *a): return self
            async def execute(self): return True
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
        return _P()


def _run(c):
    return asyncio.run(c)


def _setup_two_nodes(r: _R):
    now = int(time.time())
    r.hashes["hs:conn:X2"] = {"host": "10.0.0.2", "port": "22", "username": "u"}
    r.hashes["hs:conn:X1"] = {"host": "10.0.0.1", "port": "22", "username": "u"}
    r.hashes["hs:node:X1"] = {"last_seen": str(now), "agent_addr": "http://x1:9100"}
    r.hashes["hs:node:X2"] = {"last_seen": str(now), "agent_addr": "http://x2:9100"}


class _Resp:
    def __init__(self, present): self._p = present
    def json(self): return {"present": self._p}


def test_ensure_image_local():
    r = _R()
    _setup_two_nodes(r)
    cli = AsyncMock()
    cli.post = AsyncMock(return_value=_Resp(True))
    with patch("httpx.AsyncClient") as ac:
        ac.return_value.__aenter__ = AsyncMock(return_value=cli)
        ac.return_value.__aexit__ = AsyncMock(return_value=False)
        with patch.object(model_dist, "_agent_addr", AsyncMock(side_effect=lambda r_, n: f"http://{n.lower()}:9100")):
            out = _run(model_dist.ensure_image(r, "X2", "vllm/x:latest"))
    assert out == "local"


def test_ensure_image_copy_from_peer():
    r = _R()
    _setup_two_nodes(r)
    cli = AsyncMock()

    async def fake_post(url, json=None):
        return _Resp(present=("x1" in url))   # 只 X1 有
    cli.post = fake_post
    copied = {}
    with patch("httpx.AsyncClient") as ac, \
         patch.object(model_dist, "_agent_addr", AsyncMock(side_effect=lambda r_, n: f"http://{n.lower()}:9100")), \
         patch.object(model_dist, "copy_image_between_nodes",
                      AsyncMock(side_effect=lambda r_, s, d, i: copied.update(src=s))):
        ac.return_value.__aenter__ = AsyncMock(return_value=cli)
        ac.return_value.__aexit__ = AsyncMock(return_value=False)
        out = _run(model_dist.ensure_image(r, "X2", "vllm/x:latest"))
    assert out == "copy:X1" and copied["src"] == "X1"


def test_ensure_image_none_anywhere_raises():
    r = _R()
    _setup_two_nodes(r)
    cli = AsyncMock()
    cli.post = AsyncMock(return_value=_Resp(False))
    with patch("httpx.AsyncClient") as ac, \
         patch.object(model_dist, "_agent_addr", AsyncMock(side_effect=lambda r_, n: f"http://{n.lower()}:9100")):
        ac.return_value.__aenter__ = AsyncMock(return_value=cli)
        ac.return_value.__aexit__ = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError, match="无节点有镜像"):
            _run(model_dist.ensure_image(r, "X2", "vllm/x:latest"))


def test_ensure_image_skips_offline_and_tombstone():
    r = _R()
    _setup_two_nodes(r)
    r.hashes["hs:node:X1"]["last_seen"] = "100"          # X1 离线
    r.kv["hs:node_del:X3"] = "1"                          # X3 墓碑
    r.hashes["hs:conn:X3"] = {"host": "10.0.0.3"}
    cli = AsyncMock()
    cli.post = AsyncMock(return_value=_Resp(False))
    with patch("httpx.AsyncClient") as ac, \
         patch.object(model_dist, "_agent_addr", AsyncMock(side_effect=lambda r_, n: f"http://{n.lower()}:9100")):
        ac.return_value.__aenter__ = AsyncMock(return_value=cli)
        ac.return_value.__aexit__ = AsyncMock(return_value=False)
        with pytest.raises(RuntimeError):
            _run(model_dist.ensure_image(r, "X2", "vllm/x:latest"))
    # X1 离线所以没被问 images/has（只 X2 本机被问一次）
    asked = [c.args[0] for c in cli.post.call_args_list] if cli.post.call_args_list else []
    assert not any("x1" in str(a) for a in asked)

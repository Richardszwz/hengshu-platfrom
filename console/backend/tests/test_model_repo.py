"""全局模型仓库：配置存取（密码加密不落明文）/ 注入校验 / 挂载命令 / ensure_model 优先级链。"""
import asyncio
import json
from unittest.mock import AsyncMock, patch

import pytest
from app import model_dist, model_repo


class _FakeRedis:
    def __init__(self):
        self.kv = {}
        self.hashes = {}
        self.lists = {}

    async def get(self, k): return self.kv.get(k)
    async def set(self, k, v): self.kv[k] = v
    async def hget(self, k, f): return self.hashes.get(k, {}).get(f)
    async def hgetall(self, k): return self.hashes.get(k, {})
    async def hset(self, k, *a, **kw): self.hashes.setdefault(k, {}).update(kw.get("mapping", {}))
    async def rpush(self, k, v): self.lists.setdefault(k, []).append(v)
    async def ltrim(self, k, a, b): pass

    def pipeline(self):
        outer = self

        class _P:
            def rpush(self, k, v):
                outer.lists.setdefault(k, []).append(v)
                return self
            def ltrim(self, k, a, b): return self
            async def execute(self): return True
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
        return _P()


def _run(coro):
    return asyncio.run(coro)


def test_repo_set_encrypts_password():
    r = _FakeRedis()
    out = _run(model_repo.set_repo(r, {"enabled": True, "type": "samba",
                                       "url": "//10.0.0.5/models", "username": "u",
                                       "password": "secret123"}))
    assert out["enabled"] is True and out["password_set"] is True
    stored = json.loads(r.kv[model_repo.REPO_KEY])
    assert "secret123" not in json.dumps(stored)          # 明文不落库
    assert stored["password_enc"]


def test_repo_password_kept_when_blank():
    r = _FakeRedis()
    _run(model_repo.set_repo(r, {"enabled": True, "type": "samba", "url": "//s/m",
                                 "username": "u", "password": "pw1"}))
    _run(model_repo.set_repo(r, {"enabled": True, "type": "samba", "url": "//s/m",
                                 "username": "u", "password": ""}))
    stored = json.loads(r.kv[model_repo.REPO_KEY])
    assert stored["password_enc"]                          # 旧密码保留


def test_repo_rejects_injection():
    r = _FakeRedis()
    with pytest.raises(ValueError):
        _run(model_repo.set_repo(r, {"enabled": True, "type": "nfs",
                                     "url": "server:/x; rm -rf /"}))
    with pytest.raises(ValueError):
        _run(model_repo.set_repo(r, {"enabled": True, "type": "nfs",
                                     "url": "server:/x", "mount_point": "/mnt/$(whoami)"}))


def test_mount_cmds():
    nfs = model_repo._mount_cmd({"type": "nfs", "url": "10.0.0.5:/export/m",
                                 "mount_point": "/mnt/hs"})
    assert nfs == "mount -t nfs 10.0.0.5:/export/m /mnt/hs"
    smb = model_repo._mount_cmd({"type": "samba", "url": "//10.0.0.5/m",
                                 "mount_point": "/mnt/hs", "username": "u", "password": "p"})
    assert "mount -t cifs //10.0.0.5/m /mnt/hs" in smb and "username=u,password=p" in smb
    guest = model_repo._mount_cmd({"type": "samba", "url": "//s/m",
                                   "mount_point": "/mnt/hs", "username": ""})
    assert "guest" in guest


def test_ensure_model_repo_first_chain():
    """优先级链：仓库有 → repo（不查他机不在线拉）。"""
    r = _FakeRedis()
    with patch.object(model_dist, "node_models", AsyncMock(return_value=[])), \
         patch.object(model_repo, "repo_fetch", AsyncMock(return_value=True)), \
         patch.object(model_dist, "inventory", AsyncMock(side_effect=AssertionError("不该查他机"))):
        src = _run(model_dist.ensure_model(r, "X2", "Qwen3-8B"))
    assert src == "repo"


def test_ensure_model_repo_miss_falls_to_copy():
    """仓库无货 → 回落他机拷贝。"""
    r = _FakeRedis()
    with patch.object(model_dist, "node_models", AsyncMock(return_value=[])), \
         patch.object(model_repo, "repo_fetch", AsyncMock(return_value=False)), \
         patch.object(model_dist, "inventory", AsyncMock(return_value={"X1": ["Qwen3-8B"]})), \
         patch.object(model_dist, "copy_between_nodes", AsyncMock()):
        src = _run(model_dist.ensure_model(r, "X2", "Qwen3-8B"))
    assert src == "copy:X1"


def test_ensure_model_repo_error_falls_back():
    """仓库挂载失败（抛错）→ 回落他机拷贝，链路不断。"""
    r = _FakeRedis()
    with patch.object(model_dist, "node_models", AsyncMock(return_value=[])), \
         patch.object(model_repo, "repo_fetch", AsyncMock(side_effect=RuntimeError("mount fail"))), \
         patch.object(model_dist, "inventory", AsyncMock(return_value={"X1": ["Qwen3-8B"]})), \
         patch.object(model_dist, "copy_between_nodes", AsyncMock()):
        src = _run(model_dist.ensure_model(r, "X2", "Qwen3-8B"))
    assert src == "copy:X1"
    # 事件流有 WARN 留痕
    warns = [ln for ln in r.lists.get("hs:events", []) if "仓库拉取失败" in ln]
    assert warns

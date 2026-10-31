"""显存预检 + 崩溃诊断提炼。"""
import asyncio
from unittest.mock import AsyncMock, patch

from app import model_dist


class _R:
    def __init__(self):
        self.kv = {}
        self.hashes = {}

    async def hgetall(self, k): return self.hashes.get(k, {})
    async def hget(self, k, f): return self.hashes.get(k, {}).get(f)
    async def get(self, k): return self.kv.get(k)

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


def _node(vram_gb, gpus=1):
    return {"vram_total_gb": str(vram_gb), "gpu_count": str(gpus), "last_seen": "1"}


class _Resp:
    def __init__(self, models): self._m = models
    def json(self): return {"models": self._m}


def _cli(models):
    cli = AsyncMock()
    cli.post = AsyncMock(return_value=_Resp(models))
    return cli


def _patch_stack(r, models):
    cli = _cli(models)
    ac = AsyncMock()
    ac.__aenter__ = AsyncMock(return_value=cli)
    ac.__aexit__ = AsyncMock(return_value=False)
    return patch("app.model_dist.httpx.AsyncClient", return_value=ac), \
        patch.object(model_dist, "_agent_addr", AsyncMock(return_value="http://x:9100")), \
        patch.object(model_dist, "inventory", AsyncMock(return_value={}))


def test_preflight_blocks_oversized():
    """5080 16GB 单卡跑 27B-NVFP4（14.3GB 权重 ×1.25=17.9 > 12.8）→ 拦截。"""
    r = _R()
    r.hashes["hs:node:X2"] = _node(15.5, 1)
    r.hashes["hs:conn:X2"] = {"host": "h", "username": "u"}
    p1, p2, p3 = _patch_stack(r, [{"name": "Qwen3.6-27B-NVFP4", "size_mb": 14600}])
    with p1, p2, p3:
        veto = _run(model_dist.preflight_vram(r, "X2", "Qwen3.6-27B-NVFP4", "vllm serve /models/Qwen3.6-27B-NVFP4"))
    assert veto and "拦截" in veto and "tensor-parallel" in veto


def test_preflight_passes_with_tp8():
    """同模型 8 卡 TP=8（预算 15.5×8×0.8=99.2）→ 放行。"""
    r = _R()
    r.hashes["hs:node:X2"] = _node(15.5, 8)
    r.hashes["hs:conn:X2"] = {"host": "h", "username": "u"}
    p1, p2, p3 = _patch_stack(r, [{"name": "Qwen3.6-27B-NVFP4", "size_mb": 14600}])
    with p1, p2, p3:
        veto = _run(model_dist.preflight_vram(r, "X2", "Qwen3.6-27B-NVFP4",
                                              "vllm serve /models/Qwen3.6-27B-NVFP4 --tensor-parallel-size 8"))
    assert veto is None


def test_preflight_missing_data_passes():
    """旧 agent 无 vram_total_gb → 放行（护栏不挡路）。"""
    r = _R()
    r.hashes["hs:node:X2"] = {"gpu_count": "1"}
    veto = _run(model_dist.preflight_vram(r, "X2", "any", ""))
    assert veto is None


def test_preflight_tp_capped_by_gpu_count():
    """TP=8 但只有 1 卡 → 预算按 1 卡算。"""
    r = _R()
    r.hashes["hs:node:X2"] = _node(15.5, 1)
    r.hashes["hs:conn:X2"] = {"host": "h", "username": "u"}
    p1, p2, p3 = _patch_stack(r, [{"name": "M", "size_mb": 14600}])
    with p1, p2, p3:
        veto = _run(model_dist.preflight_vram(r, "X2", "M", "vllm serve /models/M --tensor-parallel-size 8"))
    assert veto  # TP8 但物理 1 卡，预算不膨胀


# ---------- 崩溃诊断提炼在 agent/tests/test_diagnose.py 覆盖 ----------

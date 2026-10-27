"""T2 调度打分 v2 + shadow 模式测试。"""
import asyncio
import json
import sys
from pathlib import Path

import fakeredis.aioredis

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import balancer
from app.config import settings
from app.registry import Instance


def _inst(iid: str, **metrics) -> Instance:
    node, _, port = iid.partition(":")
    return Instance(node_id=node, port=int(port or 8100), model="m", framework="vllm",
                    url=f"http://{iid}", status="running", metrics=metrics)


class TestScoreV2:
    def test_idle_beats_queued(self):
        """主信号方向：排队多的实例分数更低（即使 GPU util 一样）。"""
        idle = _inst("A:1", m_gpu_util=90, m_vram=50, m_queue=0, m_kv=20, m_ttft_win=100)
        busy = _inst("B:1", m_gpu_util=10, m_vram=50, m_queue=6, m_kv=80, m_ttft_win=900)
        # v1 会选 busy（GPU util 低），v2 必须选 idle（排队/KV/TTFT 全优）
        assert balancer.score_v2(idle) > balancer.score_v2(busy)

    def test_gpu_util_not_sorting_signal(self):
        """GPU util 不再是排序信号：util 低但排队多的实例输给 util 高但空的。"""
        prefilled = _inst("A:1", m_gpu_util=95, m_vram=60, m_queue=0, m_kv=30, m_ttft_win=120)
        decode_backlog = _inst("B:1", m_gpu_util=15, m_vram=60, m_queue=7, m_kv=90, m_ttft_win=1500)
        assert balancer.score_v2(prefilled) > balancer.score_v2(decode_backlog)

    def test_vram_gate_demotes(self):
        """准入闸门：VRAM ≥98% → 分数 ×0.01 排尾（但不剔除）。"""
        full = _inst("A:1", m_gpu_util=0, m_vram=99, m_queue=0, m_kv=10, m_ttft_win=50)
        normal = _inst("B:1", m_gpu_util=50, m_vram=70, m_queue=4, m_kv=60, m_ttft_win=500)
        assert balancer.score_v2(full) < balancer.score_v2(normal) * 0.05
        assert balancer.score_v2(full) > 0      # 排尾不归零——满载集群仍可兜底

    def test_kv_gate_demotes(self):
        full_kv = _inst("A:1", m_vram=50, m_queue=0, m_kv=99.5, m_ttft_win=50)
        normal = _inst("B:1", m_vram=50, m_queue=2, m_kv=50, m_ttft_win=300)
        assert balancer.score_v2(full_kv) < balancer.score_v2(normal)

    def test_window_ttft_fallback(self):
        """老 agent 无 m_ttft_win → 回落累计 m_ttft。"""
        old_agent = _inst("A:1", m_queue=0, m_kv=10, m_ttft=1000.0)   # 无 m_ttft_win
        new_agent = _inst("B:1", m_queue=0, m_kv=10, m_ttft=100, m_ttft_win=100)
        assert balancer.score_v2(new_agent) > balancer.score_v2(old_agent)

    def test_weights_overridable(self, monkeypatch):
        """权重 env 可覆盖：把 waiting 权重调到 0，排队多的反而赢（KV/TTFT 主导）。"""
        a = _inst("A:1", m_queue=8, m_kv=5, m_ttft_win=50)     # 排队满但 KV/TTFT 极好
        b = _inst("B:1", m_queue=0, m_kv=90, m_ttft_win=1800)  # 空队但 KV/TTFT 差
        monkeypatch.setattr(settings, "sched_v2_w_waiting", 0.0)
        monkeypatch.setattr(settings, "sched_v2_w_kv", 0.5)
        monkeypatch.setattr(settings, "sched_v2_w_ttft", 0.5)
        assert balancer.score_v2(a) > balancer.score_v2(b)


class TestSchedulerMode:
    def test_v1_default_unchanged(self, monkeypatch):
        """默认 v1：打分器=旧公式（GPU util 主导）。"""
        monkeypatch.setattr(settings, "scheduler_mode", "v1")
        low_gpu = _inst("A:1", m_gpu_util=5, m_vram=30, m_queue=7, m_kv=95, m_ttft_win=1800)
        hi_gpu = _inst("B:1", m_gpu_util=95, m_vram=30, m_queue=0, m_kv=10, m_ttft_win=100)
        assert balancer.pick([low_gpu, hi_gpu]).inst_id == "A:1"   # v1 选 GPU util 低的

    def test_v2_picks_by_queue_kv(self, monkeypatch):
        monkeypatch.setattr(settings, "scheduler_mode", "v2")
        low_gpu = _inst("A:1", m_gpu_util=5, m_vram=30, m_queue=7, m_kv=95, m_ttft_win=1800)
        hi_gpu = _inst("B:1", m_gpu_util=95, m_vram=30, m_queue=0, m_kv=10, m_ttft_win=100)
        assert balancer.pick([low_gpu, hi_gpu]).inst_id == "B:1"   # v2 选排队/KV/TTFT 优的

    def test_shadow_v1_effective_and_records(self, monkeypatch):
        """shadow：v1 生效（选 GPU util 低的），记录写 hs:shadow:log 含 v2 选择。"""
        monkeypatch.setattr(settings, "scheduler_mode", "shadow")
        low_gpu = _inst("A:1", m_gpu_util=5, m_vram=30, m_queue=7, m_kv=95, m_ttft_win=1800)
        hi_gpu = _inst("B:1", m_gpu_util=95, m_vram=30, m_queue=0, m_kv=10, m_ttft_win=100)
        pool = [low_gpu, hi_gpu]
        chosen = balancer.pick(pool, None)
        assert chosen.inst_id == "A:1"                             # v1 生效

        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        asyncio.run(balancer.shadow_record(r, "req-t1", pool, chosen, None))
        raw = asyncio.run(r.lrange("hs:shadow:log", 0, -1))
        assert len(raw) == 1
        rec = json.loads(raw[0])
        assert rec["request_id"] == "req-t1"
        assert rec["chosen_node_v1"] == "A:1"
        assert rec["chosen_node_v2"] == "B:1"                      # v2 选了另一个
        assert rec["agree"] is False
        assert set(rec["score_detail_v1"]) == {"A:1", "B:1"}
        assert set(rec["score_detail_v2"]) == {"A:1", "B:1"}

    def test_shadow_agree_case(self, monkeypatch):
        """两实例画像一致方向 → agree=True。"""
        monkeypatch.setattr(settings, "scheduler_mode", "shadow")
        good = _inst("A:1", m_gpu_util=10, m_vram=30, m_queue=0, m_kv=10, m_ttft_win=100)
        bad = _inst("B:1", m_gpu_util=90, m_vram=80, m_queue=7, m_kv=90, m_ttft_win=1500)
        pool = [good, bad]
        chosen = balancer.pick(pool, None)
        r = fakeredis.aioredis.FakeRedis(decode_responses=True)
        asyncio.run(balancer.shadow_record(r, "req-t2", pool, chosen, None))
        rec = json.loads(asyncio.run(r.lrange("hs:shadow:log", 0, -1))[0])
        assert rec["agree"] is True

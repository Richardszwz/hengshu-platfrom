"""负载评分调度器（方案书 §3.4 定稿口径）。

score = 0.35·(1−GPU利用率) + 0.25·(1−显存占用) + 0.25·(1−队列饱和度) + 0.15·(1−TTFT 相对水位)
      ∈ [0,1]，越大越闲。
粘性：已绑定实例的有效分 = score ÷ sticky_factor(0.7)（≈1.43× 空闲度加成），
除非明显过载，否则续打到原实例——保住 KV cache 前缀（方案书"粘性 ×0.7"决策，
实现取倒数域：分越高越闲，故除性放大）。
会话在新模型或原实例死亡时重新选择；指标归一化分位使用固定水位分母。
"""
from __future__ import annotations

from .config import settings
from .registry import Instance

W_GPU, W_VRAM, W_QUEUE, W_TTFT = 0.35, 0.25, 0.25, 0.15

QUEUE_NORM = 8.0     # 队列长度归一化分母（饱和 = 8 个排队请求）
TTFT_NORM = 2000.0   # TTFT 归一化分母（ms，2s 视为满载水位）


def score(inst: Instance) -> float:
    m = inst.metrics
    gpu = _clamp01(m.get("m_gpu_util", 0.0) / 100.0)
    vram = _clamp01(m.get("m_vram", 0.0) / 100.0)
    queue = _clamp01(m.get("m_queue", 0.0) / QUEUE_NORM)
    ttft = _clamp01(m.get("m_ttft", 0.0) / TTFT_NORM)
    return (W_GPU * (1 - gpu) + W_VRAM * (1 - vram)
            + W_QUEUE * (1 - queue) + W_TTFT * (1 - ttft))


def score_v2(inst: Instance) -> float:
    """v2 打分：排队数 / KV cache 占用 / 窗口实测 TTFT 为主信号——
    这三者直接决定「该请求进这台机器的预计首 token 时延」。
    GPU util / VRAM 降级为容量准入闸门（超阈值分数 ×0.01 排尾），不再参与排序。
    返回 ∈ [0,1]，越大预计 TTFT 越低。"""
    m = inst.metrics
    vram_pct = m.get("m_vram", 0.0)
    kv_pct = m.get("m_kv", 0.0)
    # 准入闸门：显存/KV 满 → 实际等于拒收，排尾但不剔除（剔除会让满载集群 503）
    gate = 1.0
    if vram_pct >= settings.sched_v2_vram_gate or kv_pct >= settings.sched_v2_kv_gate:
        gate = 0.01
    waiting = _clamp01(m.get("m_queue", 0.0) / QUEUE_NORM)
    kv = _clamp01(kv_pct / 100.0)
    # 窗口 TTFT 缺数据（老 agent 不上报）回落累计 TTFT，再缺回落 0（视为无信号）
    ttft_ms = m.get("m_ttft_win", 0.0) or m.get("m_ttft", 0.0)
    ttft = _clamp01(ttft_ms / TTFT_NORM)
    return gate * (settings.sched_v2_w_waiting * (1 - waiting)
                   + settings.sched_v2_w_kv * (1 - kv)
                   + settings.sched_v2_w_ttft * (1 - ttft))


def score_detail(inst: Instance) -> dict:
    """v1/v2 分项明细（shadow 记录与调度解释用）。"""
    m = inst.metrics
    return {
        "v1": round(score(inst), 4),
        "v2": round(score_v2(inst), 4),
        "raw": {"gpu_util": m.get("m_gpu_util", 0.0), "vram": m.get("m_vram", 0.0),
                "waiting": m.get("m_queue", 0.0), "kv": m.get("m_kv", 0.0),
                "ttft": m.get("m_ttft", 0.0), "ttft_win": m.get("m_ttft_win", 0.0)},
    }


def _pick_with(candidates: list[Instance], bound_inst_id: str | None,
               scorer) -> Instance:
    best, best_s = candidates[0], -1.0
    for inst in candidates:
        s = scorer(inst)
        if bound_inst_id and inst.inst_id == bound_inst_id:
            s /= settings.sticky_factor      # 空闲度域反向放大：÷0.7 ≈ 1.43× 偏好
        if s > best_s:
            best, best_s = inst, s
    return best


def pick(candidates: list[Instance], bound_inst_id: str | None = None) -> Instance:
    """从候选中选一个实例。绑定实例健康时按粘性系数加成保留。
    打分器按 SCHEDULER_MODE 分流：v2 用新打分；v1/shadow 用 v1（shadow 的记录在 chat 层做）。"""
    if not candidates:
        raise LookupError("no live instance for model")
    if len(candidates) == 1:
        return candidates[0]
    scorer = score_v2 if settings.scheduler_mode == "v2" else score
    return _pick_with(candidates, bound_inst_id, scorer)


async def shadow_record(r, request_id: str, candidates: list[Instance],
                        chosen_v1: Instance, bound_inst_id: str | None) -> None:
    """shadow 模式：v1 已生效，v2 同步计算并落 redis 环（hs:shadow:log）+ 日志行。
    供 scripts/shadow-report.py 算一致率/分差分布。"""
    import json as _json
    import logging as _log
    import time as _time
    chosen_v2 = _pick_with(candidates, bound_inst_id, score_v2)
    rec = {
        "ts": round(_time.time(), 3),
        "request_id": request_id,
        "chosen_node_v1": chosen_v1.inst_id,
        "chosen_node_v2": chosen_v2.inst_id,
        "agree": chosen_v1.inst_id == chosen_v2.inst_id,
        "score_detail_v1": {i.inst_id: round(score(i), 4) for i in candidates},
        "score_detail_v2": {i.inst_id: round(score_v2(i), 4) for i in candidates},
    }
    line = _json.dumps(rec, ensure_ascii=False)
    _log.getLogger("hengshu.shadow").info(line)
    async with r.pipeline() as p:
        p.rpush("hs:shadow:log", line)
        p.ltrim("hs:shadow:log", -settings.shadow_log_cap, -1)
        await p.execute()


def _clamp01(v: float) -> float:
    return 0.0 if v < 0 else (1.0 if v > 1 else v)

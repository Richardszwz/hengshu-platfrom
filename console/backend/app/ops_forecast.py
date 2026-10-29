"""S2 趋势预测（纯统计外推，不用大模型）：
1. disk_fill_eta：磁盘用量 7 日最小二乘回归 → 预计写满小时数
2. hardware_risk：ECC 不可纠正斜率 + Retired Pages 斜率 + 硬件级 Xid 频率 → 低/中/高
3. capacity_eta：KV 使用率回归外推（队列深度佐证）→ 预计多少天后需要加实例

设计纪律：数据不足/趋势非正 → 不出现（数据驱动显示）；所有预测可解释（输出斜率与样本数）。
"""
from __future__ import annotations

import time

from . import ops_db

_HW_XIDS = {48, 63, 64, 79, 94, 95}   # 硬件级 Xid（对照表同口径）


def _linreg(pts: list[tuple[float, float]]) -> tuple[float, float, int]:
    """最小二乘拟合 y = a + b·t（t 归一到首点起的天数）。返回 (slope_per_day, last_value, n)。"""
    n = len(pts)
    if n < 3:
        return 0.0, pts[-1][1] if pts else 0.0, n
    t0 = pts[0][0]
    xs = [(p[0] - t0) / 86400.0 for p in pts]
    ys = [p[1] for p in pts]
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 0:
        return 0.0, ys[-1], n
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True))
    return sxy / sxx, ys[-1], n


def disk_fill_eta(node_id: str, now: float | None = None) -> dict[str, dict]:
    """各挂载点写满预测：{mount: {hours, slope_gb_day, samples}}。
    斜率 ≤0（用量在降）或剩余样本不足 → 该挂载点不出现。"""
    now = now or time.time()
    since = now - 7 * 86400
    with ops_db._lock:
        rows = ops_db._connect().execute(
            "SELECT DISTINCT metric FROM node_health WHERE node_id=? AND metric LIKE 'disk_used_pct:%'",
            (node_id,)).fetchall()
    out: dict[str, dict] = {}
    for (metric,) in rows:
        mount = metric.split(":", 1)[1]
        series = ops_db.health_series(node_id, metric, since=since, limit=2000)
        if len(series) < 3:
            continue
        slope_pct, last_pct, n = _linreg([(p["ts"], p["value"]) for p in series])
        if slope_pct <= 0.01 or last_pct >= 100:
            continue
        days = (100.0 - last_pct) / slope_pct
        out[mount] = {"hours": round(days * 24, 1), "slope_pct_day": round(slope_pct, 3),
                      "samples": n}
    return out


def hardware_risk(node_id: str, now: float | None = None) -> dict:
    """硬件故障风险分档：{level: low|medium|high, reasons: [...], slopes: {...}}"""
    now = now or time.time()
    since = now - 7 * 86400
    reasons: list[str] = []
    level = 0   # 0 low / 1 medium / 2 high

    def _slope(metric: str) -> tuple[float, int]:
        s = ops_db.health_series(node_id, metric, since=since, limit=2000)
        if len(s) < 3:
            return 0.0, len(s)
        slope, _last, n = _linreg([(p["ts"], p["value"]) for p in s])
        return slope, n

    ecc_slope, _ecc_n = _slope("ecc_aggregate_uncorrectable")
    if ecc_slope > 0.5:
        level = 2
        reasons.append(f"ECC 不可纠正错误 +{ecc_slope:.1f}/天（累计增速快）")
    elif ecc_slope > 0.01:
        level = max(level, 1)
        reasons.append(f"ECC 不可纠正错误缓慢增长 +{ecc_slope:.2f}/天")

    for ret_m, label in (("retired_double_bit", "Retired Pages（双比特）"),
                         ("retired_single_bit", "Retired Pages（单比特）")):
        rs, _rn = _slope(ret_m)
        if rs > 0.01:
            lvl = 2 if "双比特" in label else 1
            level = max(level, lvl)
            reasons.append(f"{label} +{rs:.2f}/天")

    xid_n = 0
    for e in ops_db.events(node_id, since=since, limit=1000):
        if e["type"] == "xid":
            import re
            m = re.search(r"Xid (\d+)", e["detail"])
            if m and int(m.group(1)) in _HW_XIDS:
                xid_n += 1
    if xid_n >= 3:
        level = 2
        reasons.append(f"近 7 天硬件级 Xid {xid_n} 次")
    elif xid_n >= 1:
        level = max(level, 1)
        reasons.append(f"近 7 天硬件级 Xid {xid_n} 次")

    label = ["low", "medium", "high"][level]
    advice = {"low": "",
              "medium": "纳入观察清单，7 天后复核斜率",
              "high": "建议预备换卡流程：申报备件，规划该卡负载迁移窗口"}[label]
    return {"level": label, "reasons": reasons, "advice": advice,
            "slopes": {"ecc_uncorr_day": round(ecc_slope, 3)}}


def capacity_eta(node_id: str, now: float | None = None) -> dict | None:
    """容量不足预测：KV 使用率回归外推到 95% 的天数。
    KV 基线 <50% 或斜率 ≤0 → None（不出现）；队列均值 >2 时文案加急。"""
    now = now or time.time()
    since = now - 3 * 86400   # 容量趋势看近 3 天（负载变化快，窗口比硬件短）
    kv = ops_db.health_series(node_id, "m_kv", since=since, limit=3000)
    if len(kv) < 10:
        return None
    slope, last, n = _linreg([(p["ts"], p["value"]) for p in kv])
    if last < 50 or slope <= 0.5:      # 基线低或增长极慢→不预测
        return None
    days = (95.0 - last) / slope
    if days > 30:                       # 超过一个月不预报（噪声主导）
        return None
    q = ops_db.health_series(node_id, "m_queue", since=now - 3600, limit=100)
    q_avg = sum(p["value"] for p in q) / len(q) if q else 0.0
    return {"days": round(max(days, 0.1), 1), "kv_now": round(last, 1),
            "kv_slope_day": round(slope, 2), "queue_avg": round(q_avg, 1),
            "urgent": q_avg > 2,
            "samples": n}


def forecast_all(node_id: str, now: float | None = None) -> dict:
    """单节点预测汇总（API 用）。"""
    out: dict = {}
    disk = disk_fill_eta(node_id, now)
    if disk:
        out["disk_fill"] = disk
    hw = hardware_risk(node_id, now)
    if hw["level"] != "low":
        out["hardware_risk"] = hw
    cap = capacity_eta(node_id, now)
    if cap:
        out["capacity"] = cap
    return out

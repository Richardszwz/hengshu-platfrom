#!/usr/bin/env python3
"""shadow 模式决策报告：读 redis hs:shadow:log，输出 v1/v2 一致率与不一致时的分差分布。

用法：
    python scripts/shadow-report.py [--redis redis://127.0.0.1:6379/0] [--last N]

输出：markdown 报告到 stdout（可重定向存文件）。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis", default="redis://127.0.0.1:6379/0")
    ap.add_argument("--last", type=int, default=0, help="只统计最近 N 条（0=全部）")
    args = ap.parse_args()

    import redis  # 延迟导入：脚本只在分析环境跑
    r = redis.Redis.from_url(args.redis, decode_responses=True)
    raw = r.lrange("hs:shadow:log", -args.last if args.last else 0, -1)
    if not raw:
        print("# Shadow 调度报告\n\n暂无 shadow 记录（router 以 SCHEDULER_MODE=shadow 运行后产生）。")
        return 0

    recs = [json.loads(x) for x in raw]
    agree = sum(1 for x in recs if x.get("agree"))
    total = len(recs)

    # 不一致时的分差：|v2(chosen_v1) - v2(chosen_v2)| —— v2 视角下 v1 选择离最优有多远
    gaps = []
    for x in recs:
        if x.get("agree"):
            continue
        d2 = x.get("score_detail_v2") or {}
        c1, c2 = x.get("chosen_node_v1"), x.get("chosen_node_v2")
        if c1 in d2 and c2 in d2:
            gaps.append(abs(d2[c2] - d2[c1]))

    def pct(vals: list[float], p: float) -> float:
        if not vals:
            return 0.0
        vals = sorted(vals)
        k = min(len(vals) - 1, round((p / 100.0) * (len(vals) - 1)))
        return vals[k]

    print("# Shadow 调度报告（v1 生效 / v2 影子）\n")
    print(f"- 样本数：**{total}**")
    print(f"- 决策一致：**{agree}**（{agree / total * 100:.1f}%）")
    print(f"- 决策分歧：{total - agree}（{(total - agree) / total * 100:.1f}%）\n")
    if gaps:
        print("## 分歧时 v2 视角分差（v2最优分 − v1所选分）\n")
        print(f"- P50：{pct(gaps, 50):.4f}")
        print(f"- P95：{pct(gaps, 95):.4f}")
        print(f"- 均值：{statistics.mean(gaps):.4f}　最大：{max(gaps):.4f}")
        print("\n> 分差越大说明 v1 在分歧样本上偏离 v2 最优越远；长期大分歧且 v2 实测 TTFT 更好 → 可切 SCHEDULER_MODE=v2。")
    else:
        print("## 无分歧样本——v1/v2 当前完全一致\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())

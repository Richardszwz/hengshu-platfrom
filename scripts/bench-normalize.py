#!/usr/bin/env python3
"""T0 基线结果工具：vllm bench serve 输出 → 统一格式；对照报告；复现校验。

不是压测工具——只做格式归一化与比对（压测一律由 vllm bench serve 执行）。

子命令：
  normalize  --raw vllm_result.json --config bench/config.yaml --target control|hengshu --concurrency N --out bench/results/{date}-{target}.json
  report     bench/results/A.json bench/results/B.json           # 一行对照数字
  repro      bench/results/A.json bench/results/B.json           # 同 target 连跑 P95 偏差校验
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path


def _load_yaml(p: str) -> dict:
    import yaml
    return yaml.safe_load(Path(p).read_text(encoding="utf-8"))


def _unified(raw: dict, cfg: dict, target: str, concurrency: int) -> dict:
    """vllm bench serve --save-result JSON → 统一格式。
    字段名各版本有差异：p50 旧版叫 median——fallback 链兼容。"""
    def pick(*names, default=0.0):
        for n in names:
            if n in raw and raw[n] is not None:
                return float(raw[n])
        return default

    n = int(raw.get("completed") or raw.get("num_prompts") or 0)
    ok = int(raw.get("successful_requests") or n)
    return {
        "schema": "hengshu-bench/v1",
        "date": date.today().isoformat(),
        "target": target,
        "meta": cfg.get("meta", {}),
        "load": cfg.get("load", {}),
        "run": {
            "concurrency": concurrency,
            "num_prompts": n,
            "ttft_p50_ms": round(pick("p50_ttft_ms", "median_ttft_ms"), 2),
            "ttft_p95_ms": round(pick("p95_ttft_ms"), 2),
            "throughput_tps": round(pick("total_token_throughput"), 1),
            "success_rate": round(ok / n, 4) if n else 0.0,
        },
    }


def cmd_normalize(a) -> int:
    cfg = _load_yaml(a.config)
    raw = json.loads(Path(a.raw).read_text(encoding="utf-8"))
    out = _unified(raw, cfg, a.target, a.concurrency)
    Path(a.out).parent.mkdir(parents=True, exist_ok=True)
    Path(a.out).write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    r = out["run"]
    print(f"[{a.target} c={a.concurrency}] TTFT P50 {r['ttft_p50_ms']}ms / "
          f"P95 {r['ttft_p95_ms']}ms / {r['throughput_tps']} tok/s / 成功率 {r['success_rate'] * 100:.1f}% → {a.out}")
    return 0


def _load_unified(p: str) -> dict:
    d = json.loads(Path(p).read_text(encoding="utf-8"))
    if d.get("schema") != "hengshu-bench/v1":
        raise SystemExit(f"{p} 不是统一格式（schema 不符）")
    return d


def cmd_report(a) -> int:
    """一行对照数字（多档位取并发 32 为主行，全档位并列展示）。"""
    x, y = _load_unified(a.results[0]), _load_unified(a.results[1])
    ra, rb = x["run"], y["run"]
    print(f"基线 {x['target']}（c={ra['concurrency']}）：TTFT P50 {ra['ttft_p50_ms']}ms / "
          f"P95 {ra['ttft_p95_ms']}ms / 吞吐 {ra['throughput_tps']} tok/s / 成功率 {ra['success_rate'] * 100:.1f}%")
    print(f"衡枢 {y['target']}（c={rb['concurrency']}）：TTFT P50 {rb['ttft_p50_ms']}ms / "
          f"P95 {rb['ttft_p95_ms']}ms / 吞吐 {rb['throughput_tps']} tok/s / 成功率 {rb['success_rate'] * 100:.1f}%")
    if ra["ttft_p50_ms"] and rb["ttft_p50_ms"]:
        delta = (rb["ttft_p50_ms"] - ra["ttft_p50_ms"]) / ra["ttft_p50_ms"] * 100
        print(f"Δ TTFT P50：{delta:+.1f}%（负=衡枢更快）")
    return 0


def cmd_repro(a) -> int:
    """复现性验收：同 target 连跑两份，TTFT P95 偏差 < 容差。"""
    x, y = _load_unified(a.results[0]), _load_unified(a.results[1])
    tol = float((_load_yaml(a.config).get("repro") or {}).get("ttft_p95_tolerance", 0.05))
    p1, p2 = x["run"]["ttft_p95_ms"], y["run"]["ttft_p95_ms"]
    if not p1 or not p2:
        raise SystemExit("缺 TTFT P95 数据")
    dev = abs(p1 - p2) / max(p1, p2)
    print(f"TTFT P95：{p1}ms vs {p2}ms → 偏差 {dev * 100:.1f}%（容差 {tol * 100:.0f}%）"
          f" → {'通过 ✓' if dev < tol else '超差 ✗'}")
    return 0 if dev < tol else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    n = sub.add_parser("normalize")
    n.add_argument("--raw", required=True)
    n.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "bench" / "config.yaml"))
    n.add_argument("--target", required=True, choices=["control", "hengshu"])
    n.add_argument("--concurrency", type=int, required=True)
    n.add_argument("--out", required=True)
    n.set_defaults(fn=cmd_normalize)
    r = sub.add_parser("report")
    r.add_argument("results", nargs=2)
    r.set_defaults(fn=cmd_report)
    c = sub.add_parser("repro")
    c.add_argument("results", nargs=2)
    c.add_argument("--config", default=str(Path(__file__).resolve().parent.parent / "bench" / "config.yaml"))
    c.set_defaults(fn=cmd_repro)
    args = ap.parse_args()
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())

"""T0 基线结果工具测试：统一格式归一化 / 对照报告 / 复现校验。"""
import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TOOL = ROOT / "scripts" / "bench-normalize.py"
CFG = ROOT / "bench" / "config.yaml"
PY = sys.executable


def _normalize(tmp_path, raw: dict, target: str, c: int = 32) -> dict:
    rp = tmp_path / f"raw-{target}.json"
    rp.write_text(json.dumps(raw), encoding="utf-8")
    out = tmp_path / f"{target}.json"
    subprocess.run([PY, str(TOOL), "normalize", "--raw", str(rp), "--config", str(CFG),  # noqa: S603 - 测试调用固定解释器+固定脚本
                    "--target", target, "--concurrency", str(c), "--out", str(out)],
                   check=True, capture_output=True)
    return json.loads(out.read_text(encoding="utf-8"))


def test_normalize_unifies_old_and_new_field_names(tmp_path):
    """vllm 旧版输出 median_ttft_ms / 新版 p50_ttft_ms——都归一到 ttft_p50_ms。"""
    old = _normalize(tmp_path, {"completed": 100, "successful_requests": 99,
                                "total_token_throughput": 800.0,
                                "median_ttft_ms": 50.0, "p95_ttft_ms": 120.0}, "control")
    new = _normalize(tmp_path, {"completed": 100, "total_token_throughput": 900.0,
                                "p50_ttft_ms": 45.0, "p95_ttft_ms": 110.0}, "hengshu")
    assert old["run"]["ttft_p50_ms"] == 50.0
    assert old["run"]["success_rate"] == 0.99
    assert new["run"]["ttft_p50_ms"] == 45.0
    assert new["run"]["success_rate"] == 1.0          # successful_requests 缺省回落 completed
    # 统一 schema + 版本矩阵随结果落盘
    assert old["schema"] == "hengshu-bench/v1"
    assert old["meta"]["vllm_version"] and old["load"]["seed"] == 42


def test_report_and_repro(tmp_path):
    a = _normalize(tmp_path, {"completed": 10, "successful_requests": 10,
                              "total_token_throughput": 100.0,
                              "p50_ttft_ms": 100.0, "p95_ttft_ms": 200.0}, "control")
    b = _normalize(tmp_path, {"completed": 10, "successful_requests": 10,
                              "total_token_throughput": 110.0,
                              "p50_ttft_ms": 103.0, "p95_ttft_ms": 204.0}, "control")
    pa = tmp_path / "control.json"
    pb = tmp_path / "control-2.json"
    # 归一化产物已在 tmp；重命名出两份
    (tmp_path / "control.json").write_text(json.dumps(a), encoding="utf-8")
    (tmp_path / "control-2.json").write_text(json.dumps(b), encoding="utf-8")
    r = subprocess.run([PY, str(TOOL), "report", str(pa), str(pb)], capture_output=True, text=True)  # noqa: S603 - 测试调用固定解释器+固定脚本
    assert r.returncode == 0 and "TTFT P50 100.0ms" in r.stdout and "吞吐 110.0" in r.stdout
    # P95 偏差 2% < 5% → 通过
    r2 = subprocess.run([PY, str(TOOL), "repro", str(pa), str(pb)], capture_output=True, text=True)  # noqa: S603 - 测试调用固定解释器+固定脚本
    assert r2.returncode == 0 and "通过" in r2.stdout
    # 差 10% → 超差退出码 1
    c = dict(b)
    c["run"] = dict(b["run"], ttft_p95_ms=230.0)
    pc = tmp_path / "control-3.json"
    pc.write_text(json.dumps(c), encoding="utf-8")
    r3 = subprocess.run([PY, str(TOOL), "repro", str(pa), str(pc)], capture_output=True, text=True)  # noqa: S603 - 测试调用固定解释器+固定脚本
    assert r3.returncode == 1 and "超差" in r3.stdout


def test_config_yaml_pins():
    """config.yaml 必须钉死的关键字段齐全（防误删破坏可复现性）。"""
    import yaml
    c = yaml.safe_load(CFG.read_text(encoding="utf-8"))
    for k in ("vllm_version", "model", "quantization", "gpu", "gpu_count"):
        assert c["meta"].get(k), f"meta.{k} 缺失"
    for k in ("concurrency_levels", "input_len", "output_len", "temperature", "seed"):
        assert k in c["load"], f"load.{k} 缺失"
    assert c["load"]["temperature"] == 0.0
    assert c["repro"]["ttft_p95_tolerance"] == 0.05

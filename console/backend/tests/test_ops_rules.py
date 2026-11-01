"""S1 规则引擎：每规则一测 + 引擎行为（加载/通配/sustained/Xid 对照表/rules.d 覆盖）。"""
import time

import pytest
from app import ops_db, ops_engine


@pytest.fixture(autouse=True)
def tmp_db(tmp_path):
    ops_db.reset_for_test(str(tmp_path / "t.db"))
    ops_db._connect()
    ops_engine.load_rules(force=True)
    yield
    ops_db.reset_for_test(str(tmp_path / "t2.db"))


NOW = time.time()


def _ev(type_, detail, ts=None):
    return {"ts": ts or NOW, "node_id": "N1", "type": type_, "level": "ERR", "detail": detail}


def _hit(node, events):
    hits = ops_engine.evaluate(node, events, now=NOW)
    return {h["rule_id"]: h for h in hits}


# ---------- 事件型规则 ----------

def test_rule_vllm_oom_during_load():
    h = _hit("N1", [_ev("exit_abnormal", "容器异常退出 exit=137：CUDA out of memory")])
    assert "vllm-oom-during-load" in h
    assert h["vllm-oom-during-load"]["suggest_commands"]
    # 无 OOM 关键词不命中
    h2 = _hit("N1", [_ev("exit_abnormal", "容器异常退出 exit=1：config error")])
    assert "vllm-oom-during-load" not in h2


def test_rule_vllm_oom_runtime():
    h = _hit("N1", [_ev("oom_killed", "容器被 OOM killer 终止（exit 137）")])
    assert "vllm-oom-runtime" in h


def test_rule_crash_loop():
    h = _hit("N1", [_ev("crash_loop", "重启 5 次（当前 running）")])
    assert "crash-loop" in h and h["crash-loop"]["severity"] == "critical"


def test_rule_crash_loop_stale_event_no_hit():
    # 2 小时前的崩溃事件（max_age 3600）不再命中——修好的服务不被旧闻盖过
    old = _ev("crash_loop", "重启 84 次", ts=NOW - 7200)
    assert "crash-loop" not in _hit("N1", [old])


def test_rule_heartbeat_loss():
    h = _hit("N1", [_ev("heartbeat_lost", "心跳超时 300s")])
    assert "heartbeat-loss" in h


def test_rule_xid_with_meaning():
    h = _hit("N1", [_ev("xid", "Xid 79 @PCI 0000:01:00.0")])
    assert "xid-error" in h
    assert "掉线" in h["xid-error"]["diagnosis"]   # {xid_meaning} 已被 79 的释义替换
    # 未收录码走通用释义
    h2 = _hit("N1", [_ev("xid", "Xid 999 @PCI 0000:01:00.0")])
    assert "未收录" in h2["xid-error"]["diagnosis"]


def test_rule_port_conflict_and_image_missing():
    h = _hit("N1", [_ev("svc_start_failed", "启动失败: bind: address already in use port 8001")])
    assert "port-conflict" in h
    h2 = _hit("N1", [_ev("svc_start_failed", "启动失败: docker: Error image hs/vllm not found")])
    assert "image-missing" in h2


def test_rule_kv_insufficient():
    h = _hit("N1", [_ev("svc_start_failed",
                        "启动失败: ValueError: 5.62 GiB KV cache is needed, which is larger than available")])
    assert "vllm-kv-insufficient" in h
    assert "max-model-len" in h["vllm-kv-insufficient"]["suggest_commands"][0]


# ---------- 指标型规则 ----------

def test_rule_kv_cache_high_sustained():
    for i in range(4):
        ops_db.insert_health("N1", "m_kv", 95.0, ts=NOW - 120 + i * 30)
    h = _hit("N1", [])
    assert "kv-cache-high" in h
    # 毛刺不命中（只有最后一次越线）
    ops_db.reset_for_test(None)
    ops_db._connect()
    for i, v in enumerate([50.0, 60.0, 55.0, 95.0]):
        ops_db.insert_health("N1", "m_kv", v, ts=NOW - 120 + i * 30)
    h2 = _hit("N1", [])
    assert "kv-cache-high" not in h2


def test_rule_disk_fill_wildcard():
    ops_db.insert_health("N1", "disk_used_pct:/data", 91.0, ts=NOW)
    h = _hit("N1", [])
    assert "disk-fill-warning" in h
    # 低水位不命中
    ops_db.reset_for_test(None)
    ops_db._connect()
    ops_db.insert_health("N1", "disk_used_pct:/data", 70.0, ts=NOW)
    assert "disk-fill-warning" not in _hit("N1", [])


def test_rule_thermal_throttle():
    for i in range(3):
        ops_db.insert_health("N1", "m_temp", 88.0, ts=NOW - 40 + i * 15)
    assert "thermal-throttle" in _hit("N1", [])


def test_rule_ecc_uncorrectable():
    ops_db.insert_health("N1", "ecc_aggregate_uncorrectable", 2.0, ts=NOW)
    assert "ecc-uncorrectable" in _hit("N1", [])
    ops_db.reset_for_test(None)
    ops_db._connect()
    ops_db.insert_health("N1", "ecc_aggregate_uncorrectable", 0.0, ts=NOW)
    assert "ecc-uncorrectable" not in _hit("N1", [])


def test_rule_vram_fragmentation():
    for i in range(5):
        ops_db.insert_health("N1", "vram", 95.0, ts=NOW - 200 + i * 40)
    h = _hit("N1", [])
    assert "vram-fragmentation" in h
    assert h["vram-fragmentation"]["auto_fix"] == "restart_container"


# ---------- 引擎行为 ----------

def test_rules_loaded_13_plus_xid_table():
    rules = ops_engine.load_rules(force=True)
    ids = {r["id"] for r in rules}
    assert len(ids) >= 13
    assert "xid-error" in ids and "crash-loop" in ids


def test_rules_sorted_by_severity():
    ops_db.insert_health("N1", "ecc_aggregate_uncorrectable", 2.0, ts=NOW)
    hits = ops_engine.evaluate("N1", [_ev("crash_loop", "重启 9 次")], now=NOW)
    sevs = [h["severity"] for h in hits]
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    assert [order[s] for s in sevs] == sorted(order[s] for s in sevs)


def test_xid_table_loaded():
    assert "掉线" in ops_engine.xid_meaning(79)
    assert "ECC" in ops_engine.xid_meaning(48) or "双比特" in ops_engine.xid_meaning(48)

"""S2 趋势预测三算法单测：构造时序数据 → 验证 ETA 精度与无误报。"""
import random
import time

import pytest
from app import ops_db
from app import ops_forecast as fc


@pytest.fixture(autouse=True)
def tmp_db(tmp_path):
    ops_db.reset_for_test(str(tmp_path / "t.db"))
    ops_db._connect()
    yield
    ops_db.reset_for_test(str(tmp_path / "t2.db"))


NOW = time.time()
DAY = 86400.0


def _fill_disk(node, start_pct, slope_per_day, days=7, noise=0.0, points_per_day=24):
    rnd = random.Random(42)
    for i in range(days * points_per_day):
        t = NOW - (days * DAY) + i * (DAY / points_per_day)
        v = start_pct + slope_per_day * ((t - (NOW - days * DAY)) / DAY) + rnd.uniform(-noise, noise)
        ops_db.insert_health(node, "disk_used_pct:/data", v, ts=t)


def test_disk_fill_eta_linear():
    # 真值：当前 74%，+2%/天 → 写满需 13 天 = 312h
    _fill_disk("N1", 60.0, 2.0)
    eta = fc.disk_fill_eta("N1", now=NOW)
    assert "/data" in eta
    assert abs(eta["/data"]["hours"] - 312) < 312 * 0.10   # 误差 <10%
    assert eta["/data"]["samples"] > 100


def test_disk_fill_eta_with_noise():
    # 加 ±0.5% 噪声，ETA 误差仍 <10%
    _fill_disk("N1", 60.0, 2.0, noise=0.5)
    eta = fc.disk_fill_eta("N1", now=NOW)
    assert abs(eta["/data"]["hours"] - 312) < 312 * 0.10


def test_disk_fill_no_false_positive():
    # 用量稳定（斜率≈0）→ 不出预测（不误报）
    _fill_disk("N1", 70.0, 0.0, noise=0.3)
    assert fc.disk_fill_eta("N1", now=NOW) == {}
    # 用量在降 → 不出
    _fill_disk("N2", 90.0, -1.0)
    assert fc.disk_fill_eta("N2", now=NOW) == {}
    # 样本不足 → 不出
    ops_db.insert_health("N3", "disk_used_pct:/", 90.0, ts=NOW)
    assert fc.disk_fill_eta("N3", now=NOW) == {}


def test_hardware_risk_levels():
    # 干净 → low
    assert fc.hardware_risk("N1", now=NOW)["level"] == "low"
    # 单个硬件级 Xid → medium
    ops_db.insert_event("N2", "xid", "WARN", "Xid 79 @PCI 0000:01:00.0", ts=NOW - DAY)
    assert fc.hardware_risk("N2", now=NOW)["level"] == "medium"
    # ECC 不可纠正快速增长 → high
    for i in range(20):
        ops_db.insert_health("N3", "ecc_aggregate_uncorrectable", float(i), ts=NOW - 7 * DAY + i * (DAY / 3))
    r = fc.hardware_risk("N3", now=NOW)
    assert r["level"] == "high" and r["advice"]
    # 非硬件级 Xid（13）不抬级别
    ops_db.insert_event("N4", "xid", "WARN", "Xid 13 @PCI 0000:01:00.0", ts=NOW - DAY)
    assert fc.hardware_risk("N4", now=NOW)["level"] == "low"


def test_capacity_eta_growing():
    # KV 3 天从 60 涨到 75（+5%/天）→ ETA ≈ 4 天
    for i in range(36):
        t = NOW - 3 * DAY + i * (DAY / 12)
        ops_db.insert_health("N1", "m_kv", 60.0 + 5.0 * ((t - (NOW - 3 * DAY)) / DAY), ts=t)
    cap = fc.capacity_eta("N1", now=NOW)
    assert cap is not None
    assert abs(cap["days"] - 4.0) < 4.0 * 0.15
    assert cap["kv_now"] > 70


def test_capacity_no_false_positive():
    # KV 恒定 80% 不增长 → 不预测
    for i in range(30):
        ops_db.insert_health("N1", "m_kv", 80.0, ts=NOW - 3 * DAY + i * 8000)
    assert fc.capacity_eta("N1", now=NOW) is None
    # KV 低基线（30%）即使有缓慢增长也不预测
    for i in range(30):
        ops_db.insert_health("N2", "m_kv", 30.0 + i * 0.05, ts=NOW - 3 * DAY + i * 8000)
    assert fc.capacity_eta("N2", now=NOW) is None


def test_capacity_urgent_queue():
    for i in range(36):
        t = NOW - 3 * DAY + i * (DAY / 12)
        ops_db.insert_health("N1", "m_kv", 60.0 + 5.0 * ((t - (NOW - 3 * DAY)) / DAY), ts=t)
    for i in range(10):
        ops_db.insert_health("N1", "m_queue", 5.0, ts=NOW - 3600 + i * 300)
    cap = fc.capacity_eta("N1", now=NOW)
    assert cap["urgent"] is True and cap["queue_avg"] > 2

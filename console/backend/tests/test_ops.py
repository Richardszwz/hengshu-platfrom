"""S0 console 侧：ops_db 落库 / 健康分 / 磁盘 ETA（tmp 库隔离）。"""
import time

import pytest
from app import ops_db
from app.api import ops


@pytest.fixture(autouse=True)
def tmp_db(tmp_path):
    ops_db.reset_for_test(str(tmp_path / "t.db"))
    yield
    ops_db.reset_for_test(str(tmp_path / "t2.db"))


def test_health_insert_and_series():
    ops_db.insert_health("N1", "disk_used_pct:/", 50.0, ts=100.0)
    ops_db.insert_health("N1", "disk_used_pct:/", 60.0, ts=200.0)
    ops_db.insert_health("N1", "ecc_aggregate_uncorrectable", 1.0, ts=200.0)
    s = ops_db.health_series("N1", "disk_used_pct:/")
    assert [p["value"] for p in s] == [50.0, 60.0]
    latest = ops_db.latest_health("N1")
    assert latest["disk_used_pct:/"] == 60.0 and latest["ecc_aggregate_uncorrectable"] == 1.0


def test_events_query_and_prune():
    ops_db.insert_event("N1", "xid", "WARN", "Xid 79", ts=time.time() - 40 * 86400)  # 40 天前
    ops_db.insert_event("N1", "crash_loop", "WARN", "重启 5 次")
    assert len(ops_db.events("N1")) == 2
    ops_db.prune(days=30)
    evs = ops_db.events("N1")
    assert len(evs) == 1 and evs[0]["type"] == "crash_loop"


def test_fts5_probe_bool():
    ops_db._connect()
    assert isinstance(ops_db.HAS_FTS5, bool)   # 有/无都要能正常返回，不炸即过


def test_health_score_deductions():
    clean = ops._health_score({}, [])
    assert clean == 100
    ecc_bad = ops._health_score({"gpu_health": {"ecc": {"aggregate_uncorrectable": 3}}}, [])
    assert ecc_bad == 60
    xid2 = ops._health_score({}, [{"type": "xid"}, {"type": "xid"}])
    assert xid2 == 70
    crash = ops._health_score({}, [{"type": "crash_loop"}])
    assert crash == 75
    disk_hot = ops._health_score({"disks": [{"used_pct": 92}]}, [])
    assert disk_hot == 85
    floor = ops._health_score({"gpu_health": {"ecc": {"aggregate_uncorrectable": 9},
                                               "retired": {"double_bit": 2}},
                               "disks": [{"used_pct": 95}]},
                              [{"type": "xid"}] * 5 + [{"type": "oom_killed"}])
    assert floor >= 0   # 多扣分不穿底


def test_disk_eta():
    health = {"disks": [{"mount": "/data", "used_pct": 80.0, "avail_gb": 48.0}],
              "disk_slopes": {"/data": 2.0, "/other": 5.0}}   # /other 无磁盘行→不出现
    eta = ops._disk_eta(health)
    assert abs(eta["/data"] - 576.0) < 1.0   # 48GB / 2GB每天 = 24天 = 576小时
    assert "/other" not in eta

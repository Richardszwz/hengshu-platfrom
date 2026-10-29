"""S0 host_health 采集器单测：磁盘/斜率/Xid/容器事件/nvidia-smi 解析（全 mock，无真机依赖）。"""
import json
from unittest.mock import patch

from app.collectors import host_health as hh


def test_disk_usage_parses_and_skips_virtual(tmp_path):
    mounts = "/dev/sda1 / ext4 rw\nproc /proc proc rw\ntmpfs /run tmpfs rw\n"
    fake_du = type("DU", (), {"total": int(100e9), "used": int(60e9), "free": int(40e9)})()
    with patch("builtins.open", lambda p, **k: __import__("io").StringIO(mounts)), \
         patch("shutil.disk_usage", return_value=fake_du):
        out = hh.disk_usage()
    assert len(out) == 1 and out[0]["mount"] == "/"
    assert out[0]["used_pct"] == 60.0 and out[0]["avail_gb"] == 40.0


def test_disk_slope_linear(tmp_path):
    import time as _t
    now = _t.time()
    hist_file = tmp_path / "dh.json"
    with patch.object(hh, "_HISTORY", str(hist_file)), \
         patch.object(hh, "disk_usage", return_value=[{"mount": "/", "used_gb": 110.0}]):
        hist_file.write_text(json.dumps({"/": [[now - 86400, 104.0], [now - 3600, 109.5]]}))
        slopes = hh.disk_slope_gb_per_day()
    assert abs(slopes["/"] - 6.0) < 1.0   # 104→110 一天约 +6GB/天


def test_xid_regex_and_dedupe(tmp_path):
    dmesg_out = ("[Mon Jan  1 00:00:01 2026] NVRM: Xid (PCI:0000:01:00.0): 79, GPU has fallen off the bus\n"
                 "[Mon Jan  1 00:00:02 2026] normal line\n")
    state = tmp_path / "xid.pos"

    class CP:
        returncode = 0
        stdout = dmesg_out

    with patch.object(hh, "_XID_STATE", str(state)), \
         patch("subprocess.run", return_value=CP()):
        first = hh.dmesg_xid()
        assert len(first) == 1 and first[0]["code"] == 79 and first[0]["pci"] == "0000:01:00.0"
        second = hh.dmesg_xid()          # 同一份 dmesg 再扫——游标去重不重复
        assert second == []


def test_gpu_health_smi_parse():
    smi_out = """
    ECC Errors
        Volatile
            Single Bit            : 0
            Double Bit            : 2
        Aggregate
            Single Bit            : 5
            Double Bit            : 7
    Retired Pages
        Single Bit ECC            : 1
        Double Bit ECC            : 3
"""
    class CP:
        returncode = 0
        stdout = smi_out
    with patch("subprocess.run", return_value=CP()):
        out = hh._gpu_health_smi()
    assert out["ecc"]["aggregate_uncorrectable"] == 7
    assert out["ecc"]["volatile_correctable"] == 0
    assert out["retired"]["single_bit"] == 1 and out["retired"]["double_bit"] == 3


def test_container_events_anomaly_only():
    def fake_run(cmd, **k):
        class CP:
            returncode = 0
            stdout = ""
        name = cmd[-1]
        if name == "hs-svc-oom":
            CP.stdout = "true|137|1|exited|2026-01-01"
        elif name == "hs-svc-crash":
            CP.stdout = "false|1|5|exited|2026-01-01"
        elif name == "hs-svc-loop":
            CP.stdout = "false|0|4|running|2026-01-01"
        else:  # 正常容器
            CP.stdout = "false|0|0|running|2026-01-01"
        return CP()
    with patch("subprocess.run", side_effect=fake_run):
        out = hh.container_events(["hs-svc-oom", "hs-svc-crash", "hs-svc-loop", "hs-svc-ok"])
    types = {e["type"] for e in out}
    assert types == {"oom_killed", "exit_abnormal", "crash_loop"}
    assert not any("ok" in e["container"] for e in out)

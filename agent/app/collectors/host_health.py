"""S0 主机健康采集：磁盘 / GPU 硬件健康（ECC·RetiredPages·Throttle）/ dmesg Xid / 容器事件。

纪律：采集失败一律返回空（不拖垮心跳）；低频项由调用方控制节奏（60s）；
dmesg 增量读取游标落 /data（agent-data 卷持久化），重启不重复上报。
"""
from __future__ import annotations

import json
import os
import re
import time

# ---------- 磁盘 ----------

def disk_usage() -> list[dict]:
    """各挂载点用量（跳过虚拟文件系统）。返回 [{mount, total_gb, used_gb, avail_gb, used_pct}]"""
    out: list[dict] = []
    seen: set[str] = set()
    try:
        with open("/proc/mounts", encoding="utf-8") as f:
            mounts = [ln.split()[1] for ln in f if ln.strip()]
    except OSError:
        mounts = ["/"]
    import shutil
    for m in mounts:
        if m in seen or m.startswith(("/proc", "/sys", "/dev", "/run", "/snap", "/boot/efi")):
            continue
        seen.add(m)
        try:
            du = shutil.disk_usage(m)
        except OSError:
            continue
        total = du.total / 1e9
        avail = du.free / 1e9
        used = total - avail
        if total < 1:                # 忽略 <1GB 的杂项挂载
            continue
        out.append({"mount": m, "total_gb": round(total, 1), "used_gb": round(used, 1),
                    "avail_gb": round(avail, 1), "used_pct": round(used / total * 100, 1)})
    out.sort(key=lambda d: -d["used_pct"])
    return out


_HISTORY = "/data/disk-history.json"   # agent-data 卷（重装不丢）


def disk_slope_gb_per_day(samples_keep: int = 7 * 24) -> dict[str, float]:
    """磁盘用量按小时采样滚动（默认保留 7 天），返回各挂载点 GB/天 增长斜率（线性拟合两点式）。
    样本不足 2 个时点 → 该挂载点不出现（数据驱动显示纪律）。"""
    now = time.time()
    hist: dict[str, list] = {}
    try:
        with open(_HISTORY, encoding="utf-8") as f:
            hist = json.load(f)
    except (OSError, json.JSONDecodeError):
        hist = {}
    cur = {d["mount"]: d["used_gb"] for d in disk_usage()}
    for m, v in cur.items():
        pts = hist.get(m, [])
        if not pts or now - pts[-1][0] > 3500:      # ~1h 一点
            pts.append([now, v])
        hist[m] = pts[-samples_keep:]
    try:
        os.makedirs(os.path.dirname(_HISTORY), exist_ok=True)
        with open(_HISTORY, "w", encoding="utf-8") as f:
            json.dump(hist, f)
    except OSError:
        pass
    slopes: dict[str, float] = {}
    for m, pts in hist.items():
        if len(pts) < 2:
            continue
        dt_days = (pts[-1][0] - pts[0][0]) / 86400.0
        if dt_days < 0.04:                          # <1h 跨度不算（噪声）
            continue
        s = (pts[-1][1] - pts[0][1]) / dt_days
        if s > 0.01:
            slopes[m] = round(s, 3)
    return slopes


# ---------- GPU 硬件健康（ECC / Retired Pages / Throttle） ----------

def gpu_health() -> dict:
    """ECC 错误计数 + Retired Pages + Throttle Reasons。pynvml 优先，失败降级 nvidia-smi -q。"""
    try:
        return _gpu_health_nvml()
    except Exception:
        pass
    try:
        return _gpu_health_smi()
    except Exception:
        return {}


def _gpu_health_nvml() -> dict:
    import pynvml
    pynvml.nvmlInit()
    out: dict = {"ecc": {}, "retired": {}, "throttle": []}
    try:
        h = pynvml.nvmlDeviceGetHandleByIndex(0)
    except Exception:
        return {}
    # ECC（聚合+易失，可纠/不可纠）
    for label, etype in (("volatile", 0), ("aggregate", 1)):        # 0=VOLATILE 1=AGGREGATE
        for cname, ctype in (("correctable", 0), ("uncorrectable", 1)):
            try:
                v = pynvml.nvmlDeviceGetTotalEccErrors(h, ctype, etype)
                out["ecc"][f"{label}_{cname}"] = int(v)
            except Exception:
                pass
    # Retired Pages
    for label, cause in (("single_bit", 0), ("double_bit", 1)):
        try:
            v = pynvml.nvmlDeviceGetRetiredPages(h, cause)
            out["retired"][label] = len(v) if isinstance(v, list) else int(v or 0)
        except Exception:
            pass
    try:
        out["retired"]["pending"] = bool(pynvml.nvmlDeviceGetRetiredPagesPendingStatus(h))
    except Exception:
        pass
    # Throttle reasons（位掩码→人读列表）
    try:
        reasons = pynvml.nvmlDeviceGetCurrentClocksThrottleReasons(h)
        names = {0x01: "gpu_idle", 0x02: "apps_clocks", 0x04: "sw_power_cap",
                 0x08: "hw_slowdown", 0x10: "sync_boost", 0x20: "sw_thermal",
                 0x40: "hw_thermal", 0x80: "hw_power_brake"}
        out["throttle"] = [n for b, n in names.items() if reasons & b]
    except Exception:
        pass
    return out


def _gpu_health_smi() -> dict:
    """nvidia-smi -q -d ECC,RETIRED_PAGES,CLOCK 文本解析降级。"""
    import subprocess
    cp = subprocess.run(["nvidia-smi", "-q", "-d", "ECC,RETIRED_PAGES,CLOCK"],
                        capture_output=True, text=True, timeout=15)
    if cp.returncode != 0:
        return {}
    t = cp.stdout
    out: dict = {"ecc": {}, "retired": {}, "throttle": []}

    def _num(pat: str) -> int | None:
        m = re.search(pat, t, re.DOTALL)
        return int(m.group(1)) if m else None

    for label, sec in (("volatile", "Volatile"), ("aggregate", "Aggregate")):
        # 新版驱动字段名 Correctable/Uncorrectable，旧版 Single Bit/Double Bit——都匹配
        for cname, key in (("correctable", r"(?:Correctable|Single Bit)"),
                           ("uncorrectable", r"(?:Uncorrectable|Double Bit)")):
            v = _num(rf"{sec}.*?{key}\s*:\s*(\d+)")
            if v is not None:
                out["ecc"][f"{label}_{cname}"] = v
    sb = _num(r"Single Bit ECC\s*:\s*(\d+)")
    db = _num(r"Double Bit ECC\s*:\s*(\d+)")
    if sb is not None:
        out["retired"]["single_bit"] = sb
    if db is not None:
        out["retired"]["double_bit"] = db
    if not out["ecc"] and not out["retired"]:
        return {}
    return out


# ---------- dmesg Xid ----------

_XID_RE = re.compile(r"NVRM: Xid \(PCI:([0-9a-fA-F:.]+)\): (\d+)")
_XID_STATE = "/data/dmesg-xid.pos"


def dmesg_xid(max_lines: int = 200) -> list[dict]:
    """增量扫 dmesg 里的 NVRM Xid 错误。返回 [{pci, code, line}]（游标去重）。
    容器内 dmesg 可能被禁（需 --privileged 或 hostPID）——失败返回 []。"""
    import subprocess
    try:
        cp = subprocess.run(["dmesg", "--ctime"], capture_output=True, text=True, timeout=10)
        if cp.returncode != 0:
            return []
        lines = cp.stdout.splitlines()[-max_lines:]
    except Exception:
        return []
    seen: set[str] = set()
    try:
        with open(_XID_STATE, encoding="utf-8") as f:
            seen = set(json.load(f))
    except (OSError, json.JSONDecodeError):
        seen = set()
    out: list[dict] = []
    for ln in lines:
        m = _XID_RE.search(ln)
        if not m:
            continue
        key = f"{m.group(1)}:{m.group(2)}:{ln[:60]}"
        if key in seen:
            continue
        seen.add(key)
        out.append({"pci": m.group(1), "code": int(m.group(2)), "line": ln[:200]})
    if out:
        try:
            os.makedirs(os.path.dirname(_XID_STATE), exist_ok=True)
            with open(_XID_STATE, "w", encoding="utf-8") as f:
                json.dump(sorted(seen)[-500:], f)
        except OSError:
            pass
    return out


# ---------- 容器事件 ----------

def container_events(names: list[str]) -> list[dict]:
    """指定容器的异常状态事件：OOMKilled / 非零退出码 / 高重启计数。
    只在有异常时出条目（正常容器不出，数据驱动纪律）。"""
    import subprocess
    out: list[dict] = []
    for name in names:
        try:
            cp = subprocess.run(
                ["docker", "inspect", "-f",
                 "{{.State.OOMKilled}}|{{.State.ExitCode}}|{{.RestartCount}}|{{.State.Status}}|{{.State.StartedAt}}",
                 name],
                capture_output=True, text=True, timeout=15)
            if cp.returncode != 0:
                continue
            parts = cp.stdout.strip().split("|")
            if len(parts) < 5:
                continue
            oom, exit_code, restarts, status, started = parts[0], parts[1], parts[2], parts[3], parts[4]
            if oom == "true":
                out.append({"container": name, "type": "oom_killed", "level": "ERR",
                            "detail": f"容器被 OOM killer 终止（exit {exit_code}）"})
            elif status in ("exited", "dead") and exit_code not in ("0", ""):
                out.append({"container": name, "type": "exit_abnormal", "level": "ERR",
                            "detail": f"容器异常退出 exit={exit_code}（restarts={restarts}）"})
            elif status == "running" and restarts.isdigit() and int(restarts) >= 3:
                out.append({"container": name, "type": "crash_loop", "level": "WARN",
                            "detail": f"重启 {restarts} 次（当前 running，started {started}）"})
        except Exception:
            continue
    return out

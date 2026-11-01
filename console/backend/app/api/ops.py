"""AutoOps S0：设备画像 API + 健康档案落库循环。

- GET /api/ops/profile：全节点画像（redis 当前 health 字段 + SQLite 历史聚合 + 健康分）
- 后台 loop：30s 把各节点 redis health 快照增量落 SQLite（node_health / node_events）
健康分算法（0-100，扣分制）：
  ECC 不可纠正累计>0: -40；Retired double_bit>0: -30 / single_bit>0: -10
  近 24h Xid: 每个 -15（封顶 -45）；crash_loop 事件: -25；磁盘最满 >90%: -15；>80%: -5
"""
from __future__ import annotations

import asyncio
import json
import time

from fastapi import APIRouter, Depends

from .. import deps, ops_db, ops_engine, ops_forecast
from ..security import current_user, require_role

router = APIRouter(prefix="/api/ops", tags=["ops"], dependencies=[Depends(current_user)])

_HEALTHY_TTL = 3600  # 落库样本与 redis 快照比对去重的记忆窗口


def _health_score(health: dict, events_24h: list[dict]) -> int:
    score = 100
    gh = health.get("gpu_health") or {}
    ecc = gh.get("ecc") or {}
    retired = gh.get("retired") or {}
    if (ecc.get("aggregate_uncorrectable") or 0) > 0 or (ecc.get("volatile_uncorrectable") or 0) > 0:
        score -= 40
    if (retired.get("double_bit") or 0) > 0:
        score -= 30
    elif (retired.get("single_bit") or 0) > 0:
        score -= 10
    xid_n = sum(1 for e in events_24h if e["type"] == "xid")
    score -= min(45, xid_n * 15)
    if any(e["type"] in ("crash_loop", "oom_killed") for e in events_24h):
        score -= 25
    disks = health.get("disks") or []
    worst = max((d["used_pct"] for d in disks), default=0)
    if worst > 90:
        score -= 15
    elif worst > 80:
        score -= 5
    return max(0, score)


def _disk_eta(health: dict) -> dict:
    """磁盘写满预测：{mount: hours}（斜率>0 才有，否则不出现）。"""
    slopes = health.get("disk_slopes") or {}
    disks = {d["mount"]: d for d in (health.get("disks") or [])}
    eta: dict[str, float] = {}
    for m, slope in slopes.items():
        d = disks.get(m)
        if not d or slope <= 0:
            continue
        eta[m] = round(d["avail_gb"] / slope * 24, 1)   # GB/天 → 小时
    return eta


@router.get("/profile")
async def profile():
    r = deps.get()
    since_24h = time.time() - 86400
    nodes: list[dict] = []
    async for key in r.scan_iter("hs:node:*"):
        nid = key.split(":")[-1]
        h = await r.hgetall(key)
        if not h:
            continue
        health: dict = {}
        try:
            health = json.loads(h.get("health") or "{}")
        except json.JSONDecodeError:
            pass
        evs = ops_db.events(nid, since=since_24h, limit=500)
        hits = ops_engine.evaluate(nid, evs)
        # 重启计数（近 24h 事件里的 crash/exit 次数）
        restarts_24h = sum(1 for e in evs if e["type"] in ("crash_loop", "exit_abnormal", "oom_killed"))
        gh = health.get("gpu_health") or {}
        ecc_total = sum(int(v) for v in (gh.get("ecc") or {}).values())
        last_xid = next((e for e in evs if e["type"] == "xid"), None)
        nodes.append({
            "node_id": nid,
            "hostname": h.get("hostname", nid),
            "gpu_name": h.get("gpu_name", ""),
            "gpu_count": int(h.get("gpu_count") or 0),
            "online": (time.time() - float(h.get("last_seen") or 0)) < 20,
            "ecc_total": ecc_total,
            "last_xid": last_xid,
            "disk_eta": _disk_eta(health),
            "restarts_24h": restarts_24h,
            "score": _health_score(health, evs),
            "health_ts": health.get("ts"),
            "disks": health.get("disks") or [],
            "hits": hits,
            "forecast": ops_forecast.forecast_all(nid),
        })
    nodes.sort(key=lambda n: n["score"])
    return {"nodes": nodes, "fts5": ops_db.HAS_FTS5}


# ---------- S3：对话 / 动作 / 配置 ----------

from pydantic import BaseModel  # noqa: E402


class ChatReq(BaseModel):
    question: str


@router.post("/chat")
async def chat(req: ChatReq, user=Depends(current_user)):
    from .. import ops_chat
    uname = getattr(user, "get", lambda k, d=None: d)("username", "admin") if not isinstance(user, dict) \
        else user.get("username", "admin")
    return await ops_chat.answer(req.question.strip()[:500], operator=uname)


@router.get("/actions")
async def actions():
    from .. import ops_actions
    return {"actions": ops_db.list_actions(100), "config": await ops_actions.get_config()}


class ExecReq(BaseModel):
    action: str
    node_id: str
    target: str = ""
    keep_days: int = 7


@router.post("/actions/execute", dependencies=[Depends(require_role("operator"))])
async def actions_execute(req: ExecReq, user=Depends(current_user)):
    from .. import ops_actions
    uname = user.get("username", "operator") if isinstance(user, dict) else "operator"
    return await ops_actions.execute(req.action, req.node_id, req.target,
                                     operator=uname, keep_days=req.keep_days)


@router.post("/actions/confirm/{aid}", dependencies=[Depends(require_role("operator"))])
async def actions_confirm(aid: str, user=Depends(current_user)):
    from .. import ops_actions
    uname = user.get("username", "operator") if isinstance(user, dict) else "operator"
    return await ops_actions.confirm(aid, uname)


class CfgReq(BaseModel):
    autonomy_level: int | None = None
    l3_allow: dict | None = None
    llm_endpoint: str | None = None
    llm_model: str | None = None
    log_keep_days: int | None = None


@router.put("/config", dependencies=[Depends(require_role("admin"))])
async def ops_config_put(req: CfgReq):
    from .. import ops_actions
    return await ops_actions.set_config({k: v for k, v in req.model_dump().items() if v is not None})


_seen_events: set[str] = set()   # 事件去重（node:type:detail 前 80 字）


async def collect_loop(interval: float = 30.0) -> None:
    """把各节点 redis health 快照增量落 SQLite（指标时序 + 事件）。"""
    r = deps.get()
    while True:
        try:
            async for key in r.scan_iter("hs:node:*"):
                nid = key.split(":")[-1]
                raw = await r.hget(key, "health")
                if not raw:
                    continue
                try:
                    health = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                ts = float(health.get("ts") or time.time())
                # 主机温度/功耗从节点 hash 直落（thermal 规则数据源）
                for hk in ("m_temp", "m_power"):
                    hv = await r.hget(key, hk)
                    if hv:
                        try:
                            ops_db.insert_health(nid, hk, float(hv), ts)
                        except ValueError:
                            pass
                for d in health.get("disks") or []:
                    ops_db.insert_health(nid, f"disk_used_pct:{d['mount']}", d["used_pct"], ts)
                    ops_db.insert_health(nid, f"disk_avail_gb:{d['mount']}", d["avail_gb"], ts)
                for m, s in (health.get("disk_slopes") or {}).items():
                    ops_db.insert_health(nid, f"disk_slope:{m}", s, ts)
                gh = health.get("gpu_health") or {}
                for k, v in (gh.get("ecc") or {}).items():
                    ops_db.insert_health(nid, f"ecc_{k}", float(v), ts)
                for k, v in (gh.get("retired") or {}).items():
                    if isinstance(v, (int, float)):
                        ops_db.insert_health(nid, f"retired_{k}", float(v), ts)
                for x in health.get("xid_events") or []:
                    sig = f"{nid}:xid:{x.get('pci')}:{x.get('code')}:{str(x.get('line'))[:60]}"
                    if sig not in _seen_events:
                        _seen_events.add(sig)
                        ops_db.insert_event(nid, "xid", "WARN",
                                            f"Xid {x.get('code')} @PCI {x.get('pci')}", ts)
                for c in health.get("container_events") or []:
                    sig = f"{nid}:{c.get('type')}:{str(c.get('detail'))[:80]}"
                    if sig not in _seen_events:
                        _seen_events.add(sig)
                        ops_db.insert_event(nid, c.get("type", "container"), c.get("level", "WARN"),
                                            str(c.get("detail", ""))[:300], ts)
            if len(_seen_events) > 5000:      # 防内存涨
                _seen_events.clear()
            # S2 数据源：实例级 KV/队列/TTFT 落库（容量趋势预测用）
            async for ikey in r.scan_iter("hs:inst:*"):
                # hs:inst:{node}:{port} → 节点名是第 3 段（此前取 [1]="inst" 全落伪节点——S2 起就没生效）
                nid = ikey.split(":")[2] if ikey.count(":") >= 3 else "_cluster"
                ih = await r.hgetall(ikey)
                for mk in ("m_kv", "m_queue", "m_ttft_win"):
                    v = ih.get(mk)
                    if v:
                        try:
                            ops_db.insert_health(nid, mk, float(v), time.time())
                        except ValueError:
                            pass
            # 心跳丢失检测：last_seen 超时 60s 产 heartbeat_lost 事件（每节点每小时最多一条）
            now = time.time()
            async for key in r.scan_iter("hs:node:*"):
                nid = key.split(":")[-1]
                if await r.get(f"hs:node_del:{nid}"):    # 已删节点（墓碑在）不告警
                    continue
                last = float(await r.hget(key, "last_seen") or 0)
                if last and now - last > 60:
                    sig = f"{nid}:heartbeat_lost:{int((now - last) // 3600)}"
                    if sig not in _seen_events:
                        _seen_events.add(sig)
                        ops_db.insert_event(nid, "heartbeat_lost", "ERR",
                                            f"心跳超时 {int(now - last)}s（节点离线或 Agent 断连）", now)
            # 服务启动失败事件转录：扫集群事件流尾部（svc ▸ ... 启动失败）落 node_events
            raw_events = await r.lrange("hs:events", -50, -1)
            for line in raw_events:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                msg = e.get("msg", "")
                if "启动失败" in msg or "未存活" in msg:
                    sig = f"svc_fail:{msg[:100]}"
                    if sig not in _seen_events:
                        _seen_events.add(sig)
                        # 事件行里提取节点不可得（事件流不带节点字段）→ 挂到事件源未知节点标记
                        ops_db.insert_event("_cluster", "svc_start_failed", "ERR",
                                            msg[:300], float(e.get("ts", now)))
        except Exception:
            pass
        await asyncio.sleep(interval)

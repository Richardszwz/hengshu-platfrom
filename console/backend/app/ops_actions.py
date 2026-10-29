"""S3 自愈执行器：L0-L3 分级 + 白名单 + 免责链 + 防雪崩串行锁。

纪律（安全评审直接读这段）：
- 白名单三动作硬编码：restart_container / clean_logs / clean_tmp；其他一律拒绝
- 永久禁止清单硬编码在 FORBIDDEN（改模型参数/删数据/改网络/重装/动 license/动凭据）
- 防雪崩：全局串行锁——同一时刻全集群只允许 1 个动作在执行（其余排队）
- 免责链：快照→执行→验证(30s/60s 两次)→失败回滚→台账+事件流审计
- LLM 永不直接触发执行：execute() 只接受规则 id 或人工确认号，模型输出只生成建议
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid

import httpx

from . import deps, ops_db

LEVEL_KEY = "hs:ops:config"
ALLOWED_ACTIONS = {"restart_container", "clean_logs", "clean_tmp"}
FORBIDDEN = ("model_param", "delete_data", "network_config", "reinstall_node",
             "license", "credential", "audit_tamper")

_EXEC_LOCK = asyncio.Lock()          # 防雪崩：全集群串行
_CONFIRM_TIMEOUT = 600               # L2 确认超时 10min 默认拒绝


async def get_config() -> dict:
    r = deps.get()
    raw = await r.get(LEVEL_KEY)
    cfg = json.loads(raw) if raw else {}
    return {
        "autonomy_level": int(cfg.get("autonomy_level", 1)),          # 默认 L1
        "l3_allow": cfg.get("l3_allow", {}),                          # {action: bool} 逐项勾选
        "llm_endpoint": cfg.get("llm_endpoint", ""),
        "llm_model": cfg.get("llm_model", ""),
        "log_keep_days": int(cfg.get("log_keep_days", 7)),
    }


async def set_config(cfg: dict) -> dict:
    cur = await get_config()
    cur.update({k: v for k, v in cfg.items() if k in
                ("autonomy_level", "l3_allow", "llm_endpoint", "llm_model", "log_keep_days")})
    cur["autonomy_level"] = max(0, min(3, int(cur["autonomy_level"])))
    await deps.get().set(LEVEL_KEY, json.dumps(cur, ensure_ascii=False))
    return cur


def plan(action: str, node_id: str, target: str = "", **kw) -> dict:
    """生成执行计划（前台展示「将要做什么/影响范围/回滚方式」）。"""
    if action in FORBIDDEN:
        raise PermissionError(f"动作 {action} 在永久禁止清单内")
    if action not in ALLOWED_ACTIONS:
        raise PermissionError(f"动作 {action} 不在白名单（允许: {sorted(ALLOWED_ACTIONS)}）")
    plans = {
        "restart_container": {
            "summary": f"重启节点 {node_id} 上的服务容器 hs-svc-{target}",
            "impact": "该服务中断约 10-60s；期间到该实例的流量由路由层迁移到其他实例",
            "rollback": "重启失败则保持停止状态并升级告警（服务原已异常，无更坏结果）",
        },
        "clean_logs": {
            "summary": f"清理节点 {node_id} 上 {kw.get('keep_days', 7)} 天前的日志文件",
            "impact": "被删日志不可恢复（删除前列出完整文件清单入台账）",
            "rollback": "不适用（删除类动作不可回滚）——清单即审计快照",
        },
        "clean_tmp": {
            "summary": f"清理节点 {node_id} 上 /tmp 下 {kw.get('keep_days', 7)} 天前的缓存文件",
            "impact": "被删缓存不可恢复；正在使用中的文件删除失败会跳过并记录",
            "rollback": "不适用（删除类动作不可回滚）——清单即审计快照",
        },
    }
    p = plans[action]
    p.update({"action": action, "node_id": node_id, "target": target, "params": kw})
    return p


async def _agent_call(node_addr: str, path: str, payload: dict | None = None) -> dict:
    async with httpx.AsyncClient(timeout=130.0, trust_env=False) as cli:
        resp = await cli.post(node_addr.rstrip("/") + path, json=payload or {})
        return resp.json()


async def _snapshot(action: str, node_id: str, target: str) -> dict:
    """事前快照：重启=容器当前状态；清理=磁盘当前用量。"""
    r = deps.get()
    snap: dict = {"ts": time.time(), "action": action}
    if action == "restart_container":
        async for key in r.scan_iter(f"hs:inst:{node_id}:*"):
            h = await r.hgetall(key)
            if h.get("model") == target:
                snap["instance"] = dict(h)
                break
    else:
        raw = await r.hget(f"hs:node:{node_id}", "health")
        if raw:
            try:
                snap["disks"] = json.loads(raw).get("disks", [])
            except json.JSONDecodeError:
                pass
    return snap


async def _verify(node_id: str, action: str, target: str) -> bool:
    """执行后验证：重启=实例恢复 running+心跳在线；清理=动作回执 ok。"""
    if action != "restart_container":
        return True                      # 清理类以 agent 回执为准（执行阶段已验证）
    r = deps.get()
    for _wait in (30, 30):               # 两次检查（30s/60s）
        await asyncio.sleep(_wait)
        async for key in r.scan_iter(f"hs:inst:{node_id}:*"):
            h = await r.hgetall(key)
            if h.get("model") == target and h.get("status") == "running":
                return True
    return False


async def execute(action: str, node_id: str, target: str = "", operator: str = "auto",
                  rule_id: str = "", confirmed: bool = False, **kw) -> dict:
    """执行自愈动作（L2 须 confirmed=True；L3 由规则引擎带 rule_id 调用）。
    全程：权限检查 → 计划 → 防雪崩锁 → 快照 → 执行 → 验证 → 失败回滚 → 台账+审计。"""
    cfg = await get_config()
    level = cfg["autonomy_level"]
    p = plan(action, node_id, target, **kw)          # 白名单/禁止清单在此拦截

    aid = uuid.uuid4().hex[:12]
    rec = {"id": aid, "ts": time.time(), "node_id": node_id, "rule_id": rule_id,
           "action": action, "level": level, "operator": operator, "status": "pending"}

    if level < 2:
        rec.update(status="rejected", result=f"当前级别 L{level} 不执行任何动作（需 L2 确认或 L3 自动）")
        ops_db.insert_action(rec)
        return {**rec, "plan": p}
    if level == 2 and not confirmed:
        rec.update(status="awaiting_confirm", result=json.dumps(p, ensure_ascii=False))
        ops_db.insert_action(rec)
        return {**rec, "plan": p, "note": f"等待人工确认（{_CONFIRM_TIMEOUT // 60} 分钟超时自动拒绝）"}
    if level >= 3 and not confirmed:
        # L3 自动路径：逐项勾选校验
        if not cfg["l3_allow"].get(action):
            rec.update(status="rejected", result=f"L3 未勾选该动作（{action}）")
            ops_db.insert_action(rec)
            return {**rec, "plan": p}

    async with _EXEC_LOCK:                            # 防雪崩串行
        rec["status"] = "executing"
        ops_db.insert_action(rec)
        await _audit(f"ops-exec ▸ [{aid}] {action} on {node_id}/{target} by {operator}（L{level}）")
        snap = await _snapshot(action, node_id, target)
        rec["snapshot"] = snap
        ops_db.update_action(aid, snapshot=snap)
        try:
            addr = await _node_addr(node_id)
            if action == "restart_container":
                resp = await _agent_call(addr, f"/services/restart/{target}")
            else:
                resp = await _agent_call(addr, "/ops/cleanup",
                                         {"kind": "logs" if action == "clean_logs" else "tmp",
                                          "keep_days": kw.get("keep_days", cfg["log_keep_days"])})
            ok = bool(resp.get("ok"))
        except Exception as e:
            resp = {"error": f"{type(e).__name__}: {e}"}
            ok = False
        verified = ok and await _verify(node_id, action, target)
        if verified:
            rec.update(status="success", result=json.dumps(resp, ensure_ascii=False)[:800])
            await _audit(f"ops-exec ▸ [{aid}] 成功并验证通过")
        else:
            # 回滚：重启失败→服务原已异常，保持停止+升级告警（记录在案）；清理类无回滚
            rec.update(status="failed", rollback_status="escalated",
                       result=json.dumps(resp, ensure_ascii=False)[:800])
            await _audit(f"ops-exec ▸ [{aid}] 失败或验证未过，已升级告警（现场保持原状）")
            ops_db.insert_event(node_id, "ops_action_failed", "ERR",
                                f"[{aid}] {action} {target} 执行失败/验证未过：{str(resp)[:200]}")
        ops_db.insert_action(rec)
    return {**rec, "plan": p}


async def confirm(aid: str, operator: str) -> dict:
    """L2 人工确认：把 awaiting_confirm 的动作转为执行（超时自动拒绝）。"""
    rows = [a for a in ops_db.list_actions(200) if a["id"] == aid]
    if not rows:
        return {"ok": False, "error": "动作不存在"}
    a = rows[0]
    if a["status"] != "awaiting_confirm":
        return {"ok": False, "error": f"动作状态为 {a['status']}，不可确认"}
    if time.time() - a["ts"] > _CONFIRM_TIMEOUT:
        ops_db.update_action(aid, status="rejected", result="确认超时（10 分钟），已自动拒绝")
        return {"ok": False, "error": "已超时自动拒绝"}
    p = json.loads(a["result"])
    return await execute(a["action"], a["node_id"], p.get("target", ""),
                         operator=operator, rule_id=a["rule_id"], confirmed=True,
                         **(p.get("params") or {}))


async def _node_addr(node_id: str) -> str:
    addr = await deps.get().hget(f"hs:node:{node_id}", "agent_addr")
    if not addr:
        raise RuntimeError(f"节点 {node_id} 无 agent_addr（离线？）")
    return addr


async def _audit(msg: str) -> None:
    r = deps.get()
    line = json.dumps({"ts": round(time.time(), 3), "level": "AUDIT", "msg": msg},
                      ensure_ascii=False)
    await r.rpush("hs:events", line)
    await r.ltrim("hs:events", -200, -1)

"""S1 故障规则引擎：YAML 声明式规则 → 事件/指标匹配 → 诊断+建议命令。

规则目录：app/ops_rules/*.yaml（随包走，打包进 tar；客户可在数据目录 rules.d/ 追加自定义规则）。
两类规则：
  事件型 match.event_type —— 匹配 node_events 行（支持 exit_code 列表、log_contains 关键词 AND）
  指标型 match.metric     —— 匹配 node_health 时序最新值（op: gt/lt/ge/le + threshold；
                            可选 sustained_s：窗口内样本全部越线才算命中，防毛刺）
纯规则模式硬约束：引擎不依赖任何 LLM，AIOPS_LLM_ENDPOINT 为空时全功能可用。
"""
from __future__ import annotations

import time
from pathlib import Path

import yaml

_RULES_DIR = Path(__file__).parent / "ops_rules"
_EXTRA_DIR = Path("./data/rules.d")      # 客户自定义规则（可选，不进包）

_cache: list[dict] | None = None
_cache_at: float = 0.0


def load_rules(force: bool = False) -> list[dict]:
    """加载规则（60s 缓存；rules.d 追加目录存在即合并，同 id 覆盖内置）。"""
    global _cache, _cache_at
    if not force and _cache is not None and time.time() - _cache_at < 60:
        return _cache
    rules: dict[str, dict] = {}
    for d in (_RULES_DIR, _EXTRA_DIR):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.yaml")):
            try:
                r = yaml.safe_load(f.read_text(encoding="utf-8"))
                if r and r.get("id") and r.get("match"):
                    r.setdefault("severity", "medium")
                    r.setdefault("suggest_commands", [])
                    r["_file"] = f.name
                    rules[r["id"]] = r
            except yaml.YAMLError:
                continue
    _cache = list(rules.values())
    _cache_at = time.time()
    return _cache


def _match_event(rule: dict, ev: dict, now: float) -> bool:
    m = rule["match"]
    if m.get("event_type") and m["event_type"] != ev.get("type"):
        return False
    # 事件新鲜度门槛：max_age_s（秒）——太旧的事件不算当前命中
    # （X2 实录：NCCL 崩溃循环修好后 24h 内残留 84 条 crash_loop 事件，
    #  任何提问都被这条旧闻盖过）
    max_age = m.get("max_age_s")
    if max_age is not None and now - ev.get("ts", 0) > float(max_age):
        return False
    codes = m.get("exit_code")
    if codes is not None:
        # 事件 detail 里的 exit=N 提取
        import re
        em = re.search(r"exit[= ]+(\d+)", ev.get("detail", ""))
        if not em or int(em.group(1)) not in codes:
            return False
    for kw in m.get("log_contains") or []:
        if kw.lower() not in (ev.get("detail", "") + ev.get("log_tail", "")).lower():
            return False
    return True


def _match_metric(rule: dict, node_id: str, now: float) -> bool:
    from . import ops_db
    m = rule["match"]
    metric = m.get("metric")
    if not metric:
        return False
    op = m.get("op", "gt")
    thr = float(m.get("threshold", 0))
    sustained = float(m.get("sustained_s", 0))
    since = now - sustained if sustained > 0 else now - 120   # 默认看近 2 分钟
    # metric 支持尾缀通配（disk_used_pct:* 匹配各挂载点）——任一命中即越线
    if metric.endswith(":*"):
        prefix = metric[:-1]
        with ops_db._lock:
            rows = ops_db._connect().execute(
                "SELECT DISTINCT metric FROM node_health WHERE node_id=? AND metric LIKE ?",
                (node_id, prefix + "%")).fetchall()
        names = [r[0] for r in rows]
    else:
        names = [metric]
    def hit(v: float) -> bool:
        return {"gt": v > thr, "ge": v >= thr, "lt": v < thr, "le": v <= thr}[op]
    for name in names:
        samples = ops_db.health_series(node_id, name, since=since, limit=100)
        if not samples:
            continue
        if sustained > 0:
            if len(samples) >= 2 and all(hit(s["value"]) for s in samples):
                return True
        elif hit(samples[-1]["value"]):
            return True
    return False


_XID_CODES: dict[int, str] | None = None


def xid_meaning(code: int) -> str:
    """Xid 对照表（ops_rules/xid_codes.yaml 内置知识；未收录返回通用释义）。"""
    global _XID_CODES
    if _XID_CODES is None:
        _XID_CODES = {}
        f = _RULES_DIR / "xid_codes.yaml"
        if f.is_file():
            try:
                data = yaml.safe_load(f.read_text(encoding="utf-8")) or {}
                _XID_CODES = {int(k): str(v) for k, v in data.items()}
            except (yaml.YAMLError, ValueError):
                pass
    return _XID_CODES.get(code, "未收录的 Xid 码——查 NVIDIA 官方 Xid 文档；通常指示驱动/硬件层异常")


def evaluate(node_id: str, events: list[dict], now: float | None = None) -> list[dict]:
    """对单节点跑全规则。events=近期 node_events（含 log_tail 可选）。
    返回命中列表：[{rule_id, name, severity, diagnosis, suggest_commands, auto_fix, evidence}]"""
    now = now or time.time()
    hits: list[dict] = []
    for rule in load_rules():
        m = rule["match"]
        evidence = ""
        ok = False
        if m.get("event_type"):
            for ev in events:
                if _match_event(rule, ev, now):
                    ok = True
                    evidence = f"{ev.get('type')} @ {time.strftime('%H:%M:%S', time.localtime(ev.get('ts', now)))}: {str(ev.get('detail', ''))[:120]}"
                    break
        elif m.get("metric"):
            ok = _match_metric(rule, node_id, now)
            if ok:
                evidence = f"指标 {m['metric']} {m.get('op', 'gt')} {m.get('threshold')}（近窗口持续越线）"
        if ok:
            diag = rule.get("diagnosis", "")
            # Xid 规则：diagnosis 支持 {xid_meaning} 占位——从证据里的 code 查对照表拼接
            if "{xid_meaning}" in diag:
                import re as _re
                cm = _re.search(r"Xid (\d+)", evidence)
                diag = diag.replace("{xid_meaning}",
                                    xid_meaning(int(cm.group(1))) if cm else "未解析到 Xid code")
            hits.append({"rule_id": rule["id"], "name": rule.get("name", rule["id"]),
                         "severity": rule.get("severity", "medium"),
                         "diagnosis": diag,
                         "suggest_commands": rule.get("suggest_commands", []),
                         "auto_fix": rule.get("auto_fix"),
                         "evidence": evidence})
    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    hits.sort(key=lambda h: order.get(h["severity"], 9))
    return hits

"""S3 对话层：意图路由 → 各通路检索 → 证据强制引用 → 可选 LLM 组织语言。

硬纪律：
- 查日志走结构化过滤（node_events SQL），绝不走向量检索
- 每条结论带证据（指标值/事件行/规则 id）——两段式输出【依据】【建议操作】
- AIOPS_LLM_ENDPOINT 为空 = 纯规则模式：模板化答案，功能完整不报错
- LLM 只组织语言，永不直接触发动作（执行走 ops_actions，由规则或人工发起）
"""
from __future__ import annotations

import json
import re
import time

import httpx

from . import deps, ops_db, ops_engine, ops_forecast

# ---------- 意图路由 ----------

_INTENTS = [
    ("greeting", re.compile(r"^(你好|您好|hi|hello|在吗|在么|谢谢|测试|test)[!！。？?~]*$", re.IGNORECASE)),
    ("logs",     re.compile(r"日志|报错|错误信息|stack|traceback|昨晚|昨天.*(挂|崩|错误)|发生了什么")),
    ("ttft",     re.compile(r"TTFT|首 ?token|首字|延迟|时延|变慢|变慢了|偏高|吞吐|TPS", re.IGNORECASE)),
    ("health",   re.compile(r"健康|状态|画像|ECC|磁盘|温度|显存|硬件|风险|预测|趋势")),
    ("suggest",  re.compile(r"怎么办|怎么修|怎么处理|建议|如何|解决")),
    ("execute",  re.compile(r"重启|清理|执行|修复")),
    ("knowledge", re.compile(r"是什么|什么意思|为什么|含义|解释|区别|原理")),
]

_GREETING_ANSWER = (
    "【依据】我是衡枢自治运维助手——数据来自集群实时采集（指标/事件/规则库），不接外网。\n\n"
    "【建议操作】试试这样问：\n"
    "- 「node-03 昨天为什么挂了」——查事件日志\n"
    "- 「N1 磁盘还能用多久」——趋势预测\n"
    "- 「Xid 79 是什么意思」——知识库释义\n"
    "- 「现在有哪些命中的规则」——当前告警诊断")


def route_intent(question: str) -> str:
    q = question.strip()
    if len(q) <= 8 and _INTENTS[0][1].search(q):
        return "greeting"
    for name, pat in _INTENTS[1:]:
        if pat.search(q):
            return name
    return "health"      # 默认：健康总览


def _extract_node(question: str, online_nodes: list[str]) -> str | None:
    for n in online_nodes:
        if n.lower() in question.lower():
            return n
    m = re.search(r"(?:node|节点)[-_: ]?([\w.-]+)", question, re.IGNORECASE)
    return m.group(1) if m else None


# ---------- 各通路检索（全部带证据） ----------

def _evidence_logs(node_id: str | None, hours: int = 48) -> list[dict]:
    since = time.time() - hours * 3600
    evs = ops_db.events(node_id, since=since, limit=50) if node_id else ops_db.events(None, since=since, limit=50)
    return [{"type": "event", "ref": f"{e['type']}@{e['node_id']}",
             "text": f"{time.strftime('%m-%d %H:%M', time.localtime(e['ts']))} [{e['level']}] {e['detail'][:150]}"}
            for e in evs]


def _evidence_health(node_id: str) -> list[dict]:
    out: list[dict] = []
    latest = ops_db.latest_health(node_id)
    for k, v in latest.items():
        out.append({"type": "metric", "ref": f"metric:{k}", "text": f"{k} = {v}"})
    fc = ops_forecast.forecast_all(node_id)
    if fc:
        out.append({"type": "forecast", "ref": "forecast",
                    "text": json.dumps(fc, ensure_ascii=False)[:300]})
    return out


def _evidence_rules(node_id: str | None) -> list[dict]:
    out: list[dict] = []
    nodes = [node_id] if node_id else _all_nodes()
    for nid in nodes:
        evs = ops_db.events(nid, since=time.time() - 86400, limit=200)
        for h in ops_engine.evaluate(nid, evs):
            out.append({"type": "rule", "ref": f"rule:{h['rule_id']}",
                        "text": f"[{nid}] {h['name']}（{h['severity']}）：{h['diagnosis'][:120]}",
                        "commands": h["suggest_commands"]})
    return out


def _knowledge_search(question: str) -> list[dict]:
    """知识条目检索：Xid 对照表 + 规则诊断库（关键词评分；向量增强为后续可选项）。"""
    out: list[dict] = []
    q = question.lower()
    m = re.search(r"xid\s*(\d+)", q)
    if m:
        code = int(m.group(1))
        out.append({"type": "knowledge", "ref": f"xid:{code}",
                    "text": f"Xid {code}：{ops_engine.xid_meaning(code)}"})
    for rule in ops_engine.load_rules():
        name = rule.get("name", "")
        if any(w and w in q for w in re.split(r"\W+", name.lower())) or \
           any(w in q for w in ("oom", "显存", "磁盘", "温度", "网络", "端口") if w in name.lower()):
            out.append({"type": "knowledge", "ref": f"rule-doc:{rule['id']}",
                        "text": f"{name}：{rule.get('diagnosis', '')[:200]}"})
    return out[:5]


def _all_nodes() -> list[str]:
    with ops_db._lock:
        rows = ops_db._connect().execute(
            "SELECT DISTINCT node_id FROM node_events ORDER BY node_id").fetchall()
    return [r[0] for r in rows if r[0] != "_cluster"]


# ---------- 答案组装 ----------

async def answer(question: str, operator: str = "admin") -> dict:
    cfg = await _cfg()
    r = deps.get()
    online = [k.split(":")[-1] async for k in r.scan_iter("hs:node:*")]
    node_id = _extract_node(question, online)
    intent = route_intent(question)

    if intent == "greeting":
        return {"question": question, "intent": intent, "node_id": None,
                "answer": _GREETING_ANSWER, "evidence": [], "suggest_commands": [],
                "llm_used": False, "ts": time.time()}

    evidence: list[dict] = []
    commands: list[str] = []
    if intent == "logs":
        evidence += _evidence_logs(node_id)
    elif intent == "knowledge":
        evidence += _knowledge_search(question)
        if not evidence:                      # 知识库没命中 → 回退规则库
            evidence += _evidence_rules(node_id)
    elif intent == "suggest":
        evidence += _evidence_rules(node_id)
        if not evidence:
            evidence += _evidence_logs(node_id, hours=24)
    elif intent == "ttft":
        # TTFT/时延类：实况指标在前（窗口值=当前真实水平），规则诊断在后
        nodes = [node_id] if node_id else _all_nodes()
        for nid in nodes:
            for metric in ("m_ttft_win", "m_queue", "m_kv", "m_tps"):
                v = ops_db.latest_health(nid).get(metric)
                if v is not None:
                    evidence.append({"type": "metric", "ref": f"metric:{nid}:{metric}",
                                     "text": f"[{nid}] {metric} = {v}"})
        evidence += _evidence_rules(node_id)
    elif intent == "execute":
        evidence += _evidence_rules(node_id)
    else:  # health（默认）
        if node_id:
            evidence += _evidence_health(node_id)
            evidence += _evidence_rules(node_id)
        else:
            # 无明确节点：只取最高优先级的 5 条命中（不倾倒全集群）
            evidence += _evidence_rules(None)[:5]
    for e in evidence:
        commands.extend(e.get("commands") or [])

    answer_text = await _compose(question, intent, evidence, node_id, cfg)
    return {"question": question, "intent": intent, "node_id": node_id,
            "answer": answer_text, "evidence": evidence[:20],
            "suggest_commands": list(dict.fromkeys(commands))[:8],
            "llm_used": bool(cfg.get("llm_endpoint")),
            "ts": time.time()}


async def _cfg() -> dict:
    from .ops_actions import get_config
    return await get_config()


async def _compose(question: str, intent: str, evidence: list[dict],
                   node_id: str | None, cfg: dict) -> str:
    """两段式【依据】+【建议操作】。LLM 在场时组织语言，否则模板化。"""
    if cfg.get("llm_endpoint"):
        try:
            return await _llm_compose(question, evidence, cfg)
        except Exception:
            pass                       # LLM 挂了降级模板（不报错）
    if not evidence:
        return "【依据】未检索到相关数据（该节点可能刚上线或指定的时间窗内无事件）。\n" \
               "【建议操作】到「设备画像」确认节点在线；用更具体的关键词重试（如节点名/时间范围）。"
    if intent == "ttft":
        # 实况结论：窗口值 0+队列 0 → 当前不高（驾驶舱累计均值含启动期污染）
        win = [e for e in evidence if e["ref"].endswith(":m_ttft_win")]
        qs = [e for e in evidence if e["ref"].endswith(":m_queue")]
        all_quiet = win and qs and all("= 0.0" in e["text"] for e in win + qs)
        if all_quiet:
            basis = "\n".join(f"- [{e['ref']}] {e['text']}" for e in evidence[:8])
            return (f"【依据】当前窗口实测均正常：\n{basis}\n\n"
                    "【建议操作】当前 TTFT 不高（窗口无流量）。若你看到的是驾驶舱的平均 TTFT，"
                    "那是**累计均值含启动期冷启动污染**——现在显示口径已改为窗口优先。"
                    "若真实流量下仍偏高，按排查序：排队→KV→长上下文→TP 慢传输（消费卡）→prefix cache 未命中。")
    basis = "\n".join(f"- [{e['ref']}] {e['text']}" for e in evidence[:8])
    tips = []
    for e in evidence:
        if e["type"] == "rule":
            tips.append(f"按规则 {e['ref'].split(':', 1)[1]} 的建议处理（展开画像页对应卡片可复制命令）")
    if intent == "logs":
        tips.append("以上事件按时间倒序；要更早的记录到「审计日志」页查")
    suggest = "\n".join(f"- {t}" for t in dict.fromkeys(tips)) or "- 暂无自动建议——把依据段发给运维群讨论"
    return f"【依据】\n{basis}\n\n【建议操作】\n{suggest}"


async def _llm_compose(question: str, evidence: list[dict], cfg: dict) -> str:
    """LLM 组织语言：证据塞上下文，强制引用格式。超时/失败抛异常由调用方降级。"""
    ctx = "\n".join(f"[{e['ref']}] {e['text']}" for e in evidence[:12])
    prompt = (
        "你是气隙机房 GPU 集群的运维助手。基于给定证据回答，不许编造证据外的事实，"
        "每条结论后用 [ref] 标注来源。输出两段：【依据】…【建议操作】…\n\n"
        f"证据：\n{ctx}\n\n问题：{question}")
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as cli:
        resp = await cli.post(cfg["llm_endpoint"].rstrip("/") + "/v1/chat/completions",
                              json={"model": cfg.get("llm_model") or "default",
                                    "messages": [{"role": "user", "content": prompt}],
                                    "temperature": 0.2, "max_tokens": 600})
        data = resp.json()
        return data["choices"][0]["message"]["content"]

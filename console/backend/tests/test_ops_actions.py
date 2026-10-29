"""S3 自愈执行器 + 对话引擎测试（≥15）：白名单/分级/免责链/防雪崩/意图路由/证据/降级。"""
import asyncio
import json
import time
from unittest.mock import AsyncMock, patch

import pytest
from app import ops_actions, ops_chat, ops_db


@pytest.fixture(autouse=True)
def tmp_db(tmp_path):
    ops_db.reset_for_test(str(tmp_path / "t.db"))
    ops_db._connect()
    yield
    ops_db.reset_for_test(str(tmp_path / "t2.db"))


class _FakeRedis:
    def __init__(self):
        self.kv = {}
        self.hashes = {}
        self.lists = {}

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v):
        self.kv[k] = v

    async def hget(self, k, f):
        return self.hashes.get(k, {}).get(f)

    async def hgetall(self, k):
        return self.hashes.get(k, {})

    async def rpush(self, k, v):
        self.lists.setdefault(k, []).append(v)

    async def ltrim(self, k, a, b):
        pass

    async def scan_iter(self, pat="*"):
        import fnmatch
        for k in list(self.hashes):
            if fnmatch.fnmatch(k, pat):
                yield k


def _redis_with(node="N1", addr="http://n1:9100", inst_status="running"):
    r = _FakeRedis()
    r.hashes[f"hs:node:{node}"] = {"agent_addr": addr, "last_seen": str(int(time.time()))}
    r.hashes[f"hs:inst:{node}:8001"] = {"model": "Qwen3-8B", "status": inst_status}
    return r


def _run(coro):
    return asyncio.run(coro)


def _set_level(r, level, l3_allow=None):
    r.kv["hs:ops:config"] = json.dumps(
        {"autonomy_level": level, "l3_allow": l3_allow or {}, "log_keep_days": 7})


# ---------- 白名单与禁止清单 ----------

def test_plan_rejects_non_whitelist():
    with pytest.raises(PermissionError):
        ops_actions.plan("delete_model", "N1")


def test_plan_rejects_forbidden():
    for bad in ops_actions.FORBIDDEN:
        with pytest.raises(PermissionError):
            ops_actions.plan(bad, "N1")


def test_plan_three_allowed_have_full_text():
    for act in ("restart_container", "clean_logs", "clean_tmp"):
        p = ops_actions.plan(act, "N1", "svc-a")
        assert p["summary"] and p["impact"] and p["rollback"]


# ---------- 分级 ----------

def test_l1_rejects_execution():
    r = _redis_with()
    _set_level(r, 1)
    with patch.object(ops_actions.deps, "get", return_value=r):
        res = _run(ops_actions.execute("restart_container", "N1", "Qwen3-8B"))
    assert res["status"] == "rejected" and "L1" in res["result"]
    assert res["plan"]["summary"]          # 计划照常展示


def test_l2_awaits_confirmation():
    r = _redis_with()
    _set_level(r, 2)
    with patch.object(ops_actions.deps, "get", return_value=r):
        res = _run(ops_actions.execute("restart_container", "N1", "Qwen3-8B"))
    assert res["status"] == "awaiting_confirm"
    assert "影响" in json.dumps(res["plan"], ensure_ascii=False) or "impact" in res["plan"]


def test_l2_confirm_timeout_rejects():
    r = _redis_with()
    _set_level(r, 2)
    with patch.object(ops_actions.deps, "get", return_value=r):
        res = _run(ops_actions.execute("restart_container", "N1", "Qwen3-8B"))
        ops_db.update_action(res["id"], ts=time.time() - 700)   # 造 11 分钟前的待确认
        out = _run(ops_actions.confirm(res["id"], "admin"))
    assert out["ok"] is False and "超时" in out["error"]
    a = next(x for x in ops_db.list_actions() if x["id"] == res["id"])
    assert a["status"] == "rejected"


def test_l3_unchecked_action_rejects():
    r = _redis_with()
    _set_level(r, 3, l3_allow={"clean_logs": True})
    with patch.object(ops_actions.deps, "get", return_value=r):
        res = _run(ops_actions.execute("restart_container", "N1", "Qwen3-8B",
                                       rule_id="vram-fragmentation"))
    assert res["status"] == "rejected" and "未勾选" in res["result"]


# ---------- 免责链（执行/验证/失败） ----------

def test_execute_success_chain():
    r = _redis_with()
    _set_level(r, 2)
    fake_call = AsyncMock(return_value={"ok": True})
    with patch.object(ops_actions.deps, "get", return_value=r), \
         patch.object(ops_actions, "_agent_call", fake_call), \
         patch.object(ops_actions, "_verify", AsyncMock(return_value=True)):
        res = _run(ops_actions.execute("restart_container", "N1", "Qwen3-8B",
                                       operator="admin", confirmed=True))
    assert res["status"] == "success"
    a = next(x for x in ops_db.list_actions() if x["id"] == res["id"])
    assert a["snapshot"] and a["snapshot"]["action"] == "restart_container"   # 快照在
    audit = [ln for ln in r.lists.get("hs:events", []) if "ops-exec" in ln]
    assert len(audit) >= 2                                                     # 审计链在


def test_execute_failure_escalates():
    r = _redis_with()
    _set_level(r, 2)
    with patch.object(ops_actions.deps, "get", return_value=r), \
         patch.object(ops_actions, "_agent_call", AsyncMock(return_value={"ok": False, "error": "boom"})), \
         patch.object(ops_actions, "_verify", AsyncMock(return_value=False)):
        res = _run(ops_actions.execute("restart_container", "N1", "Qwen3-8B", confirmed=True))
    assert res["status"] == "failed" and res["rollback_status"] == "escalated"
    evs = ops_db.events("N1", since=time.time() - 60)
    assert any(e["type"] == "ops_action_failed" for e in evs)


def test_execute_agent_unreachable():
    r = _redis_with()
    _set_level(r, 3, l3_allow={"clean_tmp": True})
    with patch.object(ops_actions.deps, "get", return_value=r), \
         patch.object(ops_actions, "_agent_call", AsyncMock(side_effect=TimeoutError("timeout"))):
        res = _run(ops_actions.execute("clean_tmp", "N1", rule_id="disk-fill-warning"))
    assert res["status"] == "failed"


# ---------- 防雪崩 ----------

def test_serial_lock_prevents_parallel():
    r = _redis_with()
    _set_level(r, 2)
    order: list[str] = []

    async def slow_call(addr, path, payload=None):
        order.append(f"start:{path}")
        await asyncio.sleep(0.05)
        order.append(f"end:{path}")
        return {"ok": True}

    async def main():
        with patch.object(ops_actions.deps, "get", return_value=r), \
             patch.object(ops_actions, "_agent_call", slow_call), \
             patch.object(ops_actions, "_verify", AsyncMock(return_value=True)):
            await asyncio.gather(
                ops_actions.execute("restart_container", "N1", "svc-a", confirmed=True),
                ops_actions.execute("restart_container", "N1", "svc-b", confirmed=True))

    _run(main())
    # 串行：第一个动作 end 之后才有第二个 start
    starts = [i for i, x in enumerate(order) if x.startswith("start")]
    ends = [i for i, x in enumerate(order) if x.startswith("end")]
    assert ends[0] < starts[1]


# ---------- 配置 ----------

def test_config_clamps_level():
    r = _FakeRedis()
    with patch.object(ops_actions.deps, "get", return_value=r):
        cfg = _run(ops_actions.set_config({"autonomy_level": 9}))
    assert cfg["autonomy_level"] == 3


# ---------- 对话引擎 ----------

def test_intent_routing():
    assert ops_chat.route_intent("node-03 昨天晚上为什么挂了") == "logs"
    assert ops_chat.route_intent("N1 的磁盘还能用多久") == "health"
    assert ops_chat.route_intent("这个 OOM 怎么处理") == "suggest"
    assert ops_chat.route_intent("帮我重启一下 svc-a") == "execute"
    assert ops_chat.route_intent("Xid 79 是什么意思") == "knowledge"


def test_node_extract():
    assert ops_chat._extract_node("node-03 挂了吗", ["node-03", "N1"]) == "node-03"
    assert ops_chat._extract_node("N1 磁盘", ["N1"]) == "N1"
    assert ops_chat._extract_node("整体怎么样", ["N1"]) is None


def test_answer_pure_rules_mode_two_sections():
    r = _redis_with()
    ops_db.insert_event("N1", "crash_loop", "WARN", "重启 5 次", ts=time.time())
    with patch.object(ops_chat.deps, "get", return_value=r), \
         patch.object(ops_chat, "_cfg", AsyncMock(return_value={"llm_endpoint": ""})):
        res = _run(ops_chat.answer("N1 现在健康吗"))
    assert "【依据】" in res["answer"] and "【建议操作】" in res["answer"]
    assert res["llm_used"] is False
    assert res["evidence"]                     # 证据非空
    assert any(e["ref"].startswith("rule:") for e in res["evidence"])


def test_answer_xid_knowledge():
    r = _redis_with()
    with patch.object(ops_chat.deps, "get", return_value=r), \
         patch.object(ops_chat, "_cfg", AsyncMock(return_value={"llm_endpoint": ""})):
        res = _run(ops_chat.answer("Xid 79 是什么意思"))
    assert any("掉线" in e["text"] for e in res["evidence"])


def test_answer_llm_failure_degrades():
    r = _redis_with()
    ops_db.insert_event("N1", "xid", "WARN", "Xid 79 @PCI 0000:01:00.0", ts=time.time())
    with patch.object(ops_chat.deps, "get", return_value=r), \
         patch.object(ops_chat, "_cfg", AsyncMock(return_value={"llm_endpoint": "http://x:1", "llm_model": "m"})), \
         patch.object(ops_chat, "_llm_compose", AsyncMock(side_effect=TimeoutError)):
        res = _run(ops_chat.answer("N1 昨晚发生了什么"))
    assert "【依据】" in res["answer"]         # 降级模板，不报错


def test_answer_no_data_guides():
    r = _redis_with()
    with patch.object(ops_chat.deps, "get", return_value=r), \
         patch.object(ops_chat, "_cfg", AsyncMock(return_value={"llm_endpoint": ""})):
        res = _run(ops_chat.answer("N9 的状态"))
    assert "未检索到" in res["answer"] or "【依据】" in res["answer"]


def test_greeting_short_circuit():
    assert ops_chat.route_intent("你好") == "greeting"
    assert ops_chat.route_intent("hello!") == "greeting"
    assert ops_chat.route_intent("N1 磁盘还能用多久") != "greeting"
    r = _redis_with()
    with patch.object(ops_chat.deps, "get", return_value=r), \
         patch.object(ops_chat, "_cfg", AsyncMock(return_value={"llm_endpoint": ""})):
        res = _run(ops_chat.answer("你好"))
    assert res["intent"] == "greeting"
    assert "试试这样问" in res["answer"]
    assert res["evidence"] == []               # 闲聊不倾倒证据

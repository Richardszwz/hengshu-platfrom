"""AutoOps S0：健康档案 SQLite 落库（console 内嵌，hsops 拆分时不重写）。

表：
  node_health(ts, node_id, metric, value, tags_json)  — 时序样本（给 S2 趋势预测）
  node_events(ts, node_id, type, level, detail)       — 离散事件（OOM/Xid/crash）
FTS5：S1 日志检索启用；本模块做能力自检（打包期环境差异时降级 LIKE，不炸）。
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time

_DB_PATH = os.getenv("AIOPS_DB_PATH",
                     os.path.join(os.getenv("DATA_DIR", "./data"), "aiops.db"))
_lock = threading.Lock()
_conn: sqlite3.Connection | None = None
HAS_FTS5: bool | None = None   # None=未自检


def _connect() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        os.makedirs(os.path.dirname(_DB_PATH) or ".", exist_ok=True)
        _conn = sqlite3.connect(_DB_PATH, check_same_thread=False)
        _conn.execute("PRAGMA journal_mode=WAL")
        _init_schema(_conn)
    return _conn


def _init_schema(c: sqlite3.Connection) -> None:
    global HAS_FTS5
    c.execute("""CREATE TABLE IF NOT EXISTS node_health(
        ts REAL, node_id TEXT, metric TEXT, value REAL, tags TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_health_nm ON node_health(node_id, metric, ts)")
    c.execute("""CREATE TABLE IF NOT EXISTS node_events(
        ts REAL, node_id TEXT, type TEXT, level TEXT, detail TEXT)""")
    c.execute("CREATE INDEX IF NOT EXISTS idx_events_nt ON node_events(node_id, ts)")
    c.execute("""CREATE TABLE IF NOT EXISTS aiops_actions(
        id TEXT PRIMARY KEY, ts REAL, node_id TEXT, rule_id TEXT, action TEXT,
        level INTEGER, operator TEXT, snapshot TEXT, result TEXT, rollback_status TEXT,
        status TEXT)""")
    try:
        c.execute("CREATE VIRTUAL TABLE IF NOT EXISTS _fts_probe USING fts5(x)")
        c.execute("DROP TABLE IF EXISTS _fts_probe")
        HAS_FTS5 = True
    except sqlite3.OperationalError:
        HAS_FTS5 = False
    c.commit()


def insert_health(node_id: str, metric: str, value: float, ts: float | None = None,
                  tags: dict | None = None) -> None:
    with _lock:
        _connect().execute(
            "INSERT INTO node_health(ts,node_id,metric,value,tags) VALUES(?,?,?,?,?)",
            (ts or time.time(), node_id, metric, float(value), json.dumps(tags or {}, ensure_ascii=False)))
        _conn.commit()


def insert_event(node_id: str, type_: str, level: str, detail: str, ts: float | None = None) -> None:
    with _lock:
        _connect().execute(
            "INSERT INTO node_events(ts,node_id,type,level,detail) VALUES(?,?,?,?,?)",
            (ts or time.time(), node_id, type_, level, detail))
        _conn.commit()


def health_series(node_id: str, metric: str, since: float = 0.0, limit: int = 2000) -> list[dict]:
    with _lock:
        rows = _connect().execute(
            "SELECT ts,value,tags FROM node_health WHERE node_id=? AND metric=? AND ts>=? "
            "ORDER BY ts DESC LIMIT ?", (node_id, metric, since, limit)).fetchall()
    return [{"ts": r[0], "value": r[1], "tags": json.loads(r[2] or "{}")} for r in rows][::-1]


def events(node_id: str | None = None, since: float = 0.0, limit: int = 200) -> list[dict]:
    with _lock:
        if node_id:
            rows = _connect().execute(
                "SELECT ts,node_id,type,level,detail FROM node_events WHERE node_id=? AND ts>=? "
                "ORDER BY ts DESC LIMIT ?", (node_id, since, limit)).fetchall()
        else:
            rows = _connect().execute(
                "SELECT ts,node_id,type,level,detail FROM node_events WHERE ts>=? "
                "ORDER BY ts DESC LIMIT ?", (since, limit)).fetchall()
    return [{"ts": r[0], "node_id": r[1], "type": r[2], "level": r[3], "detail": r[4]} for r in rows]


def latest_health(node_id: str) -> dict[str, float]:
    """每指标最近一个值：{metric: value}（健康分计算用）。"""
    with _lock:
        rows = _connect().execute(
            "SELECT metric, value, MAX(ts) FROM node_health WHERE node_id=? GROUP BY metric",
            (node_id,)).fetchall()
    return {r[0]: r[1] for r in rows}


def prune(days: int = 30) -> int:
    """滚动清理（默认留 30 天）。返回删除行数。"""
    cutoff = time.time() - days * 86400
    with _lock:
        c = _connect()
        n1 = c.execute("DELETE FROM node_health WHERE ts<?", (cutoff,)).rowcount
        n2 = c.execute("DELETE FROM node_events WHERE ts<?", (cutoff,)).rowcount
        c.commit()
    return n1 + n2


def reset_for_test(path: str | None = None) -> None:
    global _conn, HAS_FTS5, _DB_PATH
    if _conn is not None:
        _conn.close()
    _conn = None
    HAS_FTS5 = None
    if path:
        _DB_PATH = path


def insert_action(a: dict) -> None:
    with _lock:
        _connect().execute(
            "INSERT OR REPLACE INTO aiops_actions VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (a["id"], a["ts"], a["node_id"], a.get("rule_id", ""), a["action"],
             a.get("level", 0), a.get("operator", ""), json.dumps(a.get("snapshot", {}), ensure_ascii=False),
             a.get("result", ""), a.get("rollback_status", ""), a.get("status", "pending")))
        _conn.commit()


def update_action(aid: str, **fields) -> None:
    if not fields:
        return
    if "snapshot" in fields and not isinstance(fields["snapshot"], str):
        fields["snapshot"] = json.dumps(fields["snapshot"], ensure_ascii=False)
    cols = ", ".join(f"{k}=?" for k in fields)   # 列名来自代码内关键字参数（非用户输入），值为参数化
    with _lock:
        _connect().execute(f"UPDATE aiops_actions SET {cols} WHERE id=?",  # noqa: S608
                           (*fields.values(), aid))
        _conn.commit()


def list_actions(limit: int = 100) -> list[dict]:
    with _lock:
        rows = _connect().execute(
            "SELECT id,ts,node_id,rule_id,action,level,operator,snapshot,result,rollback_status,status "
            "FROM aiops_actions ORDER BY ts DESC LIMIT ?", (limit,)).fetchall()
    keys = ("id", "ts", "node_id", "rule_id", "action", "level", "operator",
            "snapshot", "result", "rollback_status", "status")
    out = []
    for r in rows:
        d = dict(zip(keys, r, strict=True))
        try:
            d["snapshot"] = json.loads(d["snapshot"] or "{}")
        except json.JSONDecodeError:
            pass
        out.append(d)
    return out

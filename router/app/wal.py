"""计量 WAL：Redis 挂时计量按行追加本地 JSON 文件；恢复后幂等补写。

- 行格式：{"request_id", "tid", "prompt_tokens", "completion_tokens", "total", "ts"}
- 幂等：补写先 SADD hs:wal:applied request_id——返回 0=已补过，跳过不计；
  Redis 重启丢 applied 集合的风险由 request_id 全局唯一性兜底（同 id 永不复用）。
- 文件处理：每轮 replay 把未能补写的行写回（部分失败不丢数据）；全部补成功则清空。
- 后台任务由 main.py 启动（每 wal_replay_interval 秒一轮），Redis 不通时本轮静默跳过。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

log = logging.getLogger("router.wal")


class UsageWal:
    def __init__(self, path: str):
        self.path = path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)

    def append(self, request_id: str, tid: str, usage: dict) -> None:
        """同步追加一行（计量路径上不能 await 文件 IO——单行 append 原子性靠 OS 小写缓冲）。"""
        pt = int(usage.get("prompt_tokens") or 0)
        ct = int(usage.get("completion_tokens") or 0)
        line = json.dumps({"request_id": request_id, "tid": tid,
                           "prompt_tokens": pt, "completion_tokens": ct,
                           "total": pt + ct, "ts": round(time.time(), 3)},
                          ensure_ascii=False)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(line + "\n")

    def pending(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        out = []
        with open(self.path, encoding="utf-8") as f:
            for ln in f:
                ln = ln.strip()
                if ln:
                    try:
                        out.append(json.loads(ln))
                    except json.JSONDecodeError:
                        log.warning("wal 坏行跳过: %s", ln[:120])
        return out

    async def replay(self, r) -> int:
        """补写一轮；返回本次成功补写条数。Redis 异常向上抛（调用方吞）。"""
        rows = self.pending()
        if not rows:
            return 0
        applied = 0
        leftover: list[dict] = []
        for row in rows:
            rid = row.get("request_id", "")
            total = int(row.get("total") or 0)
            tid = row.get("tid", "")
            if not rid or not tid or total <= 0:
                continue                       # 坏行丢弃（不留 leftover，防死循环）
            # SADD 判重：0=已补过 → 跳过（幂等）；1=本次新补 → 三字段同写（in/out 拆分+旧字段兼容）
            if await r.sadd("hs:wal:applied", rid) == 1:
                async with r.pipeline() as p:
                    p.hincrby(f"hs:tenant:{tid}", "tokens_in_total", int(row.get("prompt_tokens") or 0))
                    p.hincrby(f"hs:tenant:{tid}", "tokens_out_total", int(row.get("completion_tokens") or 0))
                    p.hincrby(f"hs:tenant:{tid}", "tokens_total", total)
                    await p.execute()
                applied += 1
        if leftover:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                for row in leftover:
                    f.write(json.dumps(row, ensure_ascii=False) + "\n")
            os.replace(tmp, self.path)
        else:
            open(self.path, "w", encoding="utf-8").close()   # 全部补完 → 清空
        if applied:
            log.info("wal 补写 %d 条", applied)
        return applied


async def replay_loop(wal: UsageWal, r, interval: float = 10.0) -> None:
    """后台补写循环：Redis 不通时静默跳过本轮（不炸不刷日志）。"""
    while True:
        await asyncio.sleep(interval)
        try:
            await wal.replay(r)
        except Exception:
            pass

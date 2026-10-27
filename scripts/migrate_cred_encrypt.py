#!/usr/bin/env python3
"""T5 迁移脚本：hs:cred:* 里的明文记录就地加密（幂等，可反复跑）。

判定：能 decrypt 的视为已加密（跳过）；解不开的视为历史明文 → encrypt 覆盖。
默认 dry-run 只报告；--apply 才写。

用法：
    python scripts/migrate_cred_encrypt.py [--redis redis://127.0.0.1:6379/0] [--apply]
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "console" / "backend"))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--redis", default="redis://127.0.0.1:6379/0")
    ap.add_argument("--apply", action="store_true", help="实际写回（默认 dry-run 只报告）")
    args = ap.parse_args()

    import redis
    from app.crypto import assert_key_configured, decrypt, encrypt

    assert_key_configured()   # 密钥未配置直接报错退出（RuntimeError 不能被误判成「明文候选」）
    r = redis.Redis.from_url(args.redis, decode_responses=True)
    keys = sorted(r.keys("hs:cred:*"))
    if not keys:
        print("无 hs:cred:* 记录")
        return 0
    plain, already = [], []
    for k in keys:
        blob = r.get(k) or ""
        try:
            decrypt(blob)
            already.append(k)
        except RuntimeError:
            raise              # 密钥问题不是明文候选——向上抛
        except Exception:
            plain.append((k, blob))
    print(f"记录 {len(keys)} 条：已加密 {len(already)}，疑似明文 {len(plain)}")
    for k, _ in plain:
        print(f"  明文候选: {k}")
    if plain and args.apply:
        for k, blob in plain:
            r.set(k, encrypt(blob))
            print(f"  已加密: {k}")
        print("迁移完成（明文已就地加密）")
    elif plain:
        print("（dry-run）加 --apply 执行就地加密")
    return 0


if __name__ == "__main__":
    sys.exit(main())

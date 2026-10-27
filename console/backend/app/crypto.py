"""凭证加密：AES-GCM，密钥 = HKDF-SHA256(主密钥)。

T5 密钥来源（优先级从高到低）：
1. HENGSHU_CRED_KEY        环境变量
2. HENGSHU_CRED_KEY_FILE   密钥文件路径（文件内容即主密钥，尾随空白剥除）
3. MASTER_KEY              旧环境变量（兼容期保留）
4. 内置 dev 默认值         ——视为「未配置」：启动即报错，除非显式 HENGSHU_CRED_INSECURE_DEV=1
   （不静默降级；CI/本地测试显式声明使用 dev 密钥）

使用审计：decrypt 一律经 use_credential——每次解密写审计（who/target_node/action/ts），
解密失败记 decrypt_failed（异常不含明文、blob 不进日志不进堆栈消息）。
"""
from __future__ import annotations

import base64
import json
import logging
import os
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from .config import settings

log = logging.getLogger("hengshu.crypto")
_NONCE_LEN = 12
_DEV_DEFAULT = "dev-only-insecure-master-change-me"


def _resolve_master() -> str:
    key = os.environ.get("HENGSHU_CRED_KEY", "").strip()
    if key:
        return key
    key_file = os.environ.get("HENGSHU_CRED_KEY_FILE", "").strip()
    if key_file:
        with open(key_file, encoding="utf-8") as f:
            return f.read().strip()
    mk = settings.master_key
    if mk == _DEV_DEFAULT and os.environ.get("HENGSHU_CRED_INSECURE_DEV") != "1":
        raise RuntimeError(
            "凭证主密钥未配置：请设置 HENGSHU_CRED_KEY（或 HENGSHU_CRED_KEY_FILE 密钥文件）。"
            "内置 dev 密钥仅限开发环境，显式 HENGSHU_CRED_INSECURE_DEV=1 才放行。")
    return mk


def assert_key_configured() -> None:
    """启动期校验：密钥未配置 → 直接报错（不静默降级）。"""
    _resolve_master()


def _key() -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32,
                salt=b"hengshu-cred-v1", info=None).derive(
                _resolve_master().encode())


def encrypt(plaintext: str) -> str:
    nonce = os.urandom(_NONCE_LEN)
    ct = AESGCM(_key()).encrypt(nonce, plaintext.encode(), None)
    return base64.urlsafe_b64encode(nonce + ct).decode()


def decrypt(blob: str) -> str:
    raw = base64.urlsafe_b64decode(blob.encode())
    nonce, ct = raw[:_NONCE_LEN], raw[_NONCE_LEN:]
    return AESGCM(_key()).decrypt(nonce, ct, None).decode()


async def use_credential(r, blob: str, node_id: str, action: str, who: str = "system") -> str:
    """解密并写使用审计。失败也记审计（decrypt_failed），明文不进日志/异常消息。"""
    try:
        secret = decrypt(blob)
    except Exception as e:
        await _audit(r, f"cred ▸ {who} 使用 {node_id} 凭据失败（{action}）：decrypt_failed({type(e).__name__})")
        raise
    await _audit(r, f"cred ▸ {who} 使用 {node_id} 凭据（{action}）")
    return secret


async def _audit(r, msg: str) -> None:
    """审计行进事件流（与 Web 终端审计同通道，hs:events 500 环）。"""
    try:
        await r.lpush("hs:events", json.dumps(
            {"ts": int(time.time() * 1000), "level": "AUDIT", "msg": msg},
            ensure_ascii=False))
        await r.ltrim("hs:events", 0, 499)
    except Exception as e:
        log.warning("audit write failed: %s", e)

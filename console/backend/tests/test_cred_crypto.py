"""T5 节点凭据加密：密钥来源优先级 / 未配置报错 / 加解密往返 / 审计 / 明文不落库。"""
import asyncio
import json
import sys
from pathlib import Path

import fakeredis.aioredis
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture(autouse=True)
def _dev_key(monkeypatch):
    """测试显式声明 dev 密钥（HENGSHU_CRED_INSECURE_DEV=1）。"""
    monkeypatch.setenv("HENGSHU_CRED_INSECURE_DEV", "1")
    monkeypatch.delenv("HENGSHU_CRED_KEY", raising=False)
    monkeypatch.delenv("HENGSHU_CRED_KEY_FILE", raising=False)
    yield


def test_roundtrip():
    from app.crypto import decrypt, encrypt
    blob = encrypt("s3cret-密码")
    assert decrypt(blob) == "s3cret-密码"
    assert "s3cret" not in blob and "密码" not in blob      # 密文不含明文


def test_env_key_priority(monkeypatch):
    """HENGSHU_CRED_KEY 优先于一切；换密钥后旧密文解不开（证明真换了钥）。"""
    from app.crypto import decrypt, encrypt
    monkeypatch.setenv("HENGSHU_CRED_KEY", "env-key-1")
    blob = encrypt("abc")
    assert decrypt(blob) == "abc"
    monkeypatch.setenv("HENGSHU_CRED_KEY", "env-key-2")
    with pytest.raises(Exception):  # noqa: B017 - 解密失败类型由底层库定（InvalidTag/ValueError/binascii.Error），此处只断言「会失败」
        decrypt(blob)


def test_key_file(monkeypatch, tmp_path):
    """密钥文件路径读取（尾随换行剥除）。"""
    from app.crypto import decrypt, encrypt
    kf = tmp_path / "cred.key"
    kf.write_text("file-key-xyz\n", encoding="utf-8")
    monkeypatch.setenv("HENGSHU_CRED_KEY_FILE", str(kf))
    assert decrypt(encrypt("via-file")) == "via-file"


def test_unconfigured_raises(monkeypatch):
    """未配置且无显式 dev 豁免 → 启动校验报错（不静默降级）。"""
    from app.crypto import assert_key_configured
    monkeypatch.delenv("HENGSHU_CRED_INSECURE_DEV", raising=False)
    with pytest.raises(RuntimeError, match="凭证主密钥未配置"):
        assert_key_configured()


def test_use_credential_audit():
    """每次使用写审计：who/target/action 全在；明文不进审计。"""
    from app.crypto import encrypt, use_credential
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    blob = encrypt("topsecret-pw")
    out = asyncio.run(use_credential(r, blob, "S3", "Web 终端连接", who="admin"))
    assert out == "topsecret-pw"
    events = asyncio.run(r.lrange("hs:events", 0, -1))
    assert len(events) == 1
    rec = json.loads(events[0])
    assert rec["level"] == "AUDIT"
    assert "admin" in rec["msg"] and "S3" in rec["msg"] and "Web 终端连接" in rec["msg"]
    assert "topsecret" not in rec["msg"]                   # 明文不进审计


def test_use_credential_decrypt_failed_audited():
    """解密失败也记审计（decrypt_failed），且审计不含 blob 本身。"""
    from app.crypto import use_credential
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    bad = "not-a-valid-blob-!!!"
    with pytest.raises(Exception):  # noqa: B017 - 解密失败类型由底层库定（InvalidTag/ValueError/binascii.Error），此处只断言「会失败」
        asyncio.run(use_credential(r, bad, "N9", "测试", who="admin"))
    events = asyncio.run(r.lrange("hs:events", 0, -1))
    assert len(events) == 1
    rec = json.loads(events[0])
    assert "decrypt_failed" in rec["msg"] and "N9" in rec["msg"]
    assert bad not in rec["msg"]                           # blob 不进审计


def test_plaintext_not_in_redis():
    """端到端：写入 Redis 的 hs:cred 值不含明文。"""
    from app.crypto import encrypt
    r = fakeredis.aioredis.FakeRedis(decode_responses=True)
    secret = "my-real-ssh-password-123"  # noqa: S105 - 测试假密码
    asyncio.run(r.set("hs:cred:S1", encrypt(secret)))
    stored = asyncio.run(r.get("hs:cred:S1"))
    assert secret not in stored

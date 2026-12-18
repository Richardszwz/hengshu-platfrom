# hse_embed 纯函数单测：_lan_ip 解析链、_tags_ok 网络兜底
from __future__ import annotations

from app.api import hse_embed


class TestLanIp:
    def test_env_lan_ip_wins(self, monkeypatch):
        monkeypatch.setenv("LAN_IP", "10.1.2.3")
        monkeypatch.setenv("REDIS_ADVERTISE", "redis://192.168.9.9:6379/0")
        assert hse_embed._lan_ip() == "10.1.2.3"

    def test_parse_redis_advertise(self, monkeypatch):
        monkeypatch.delenv("LAN_IP", raising=False)
        monkeypatch.setenv("REDIS_ADVERTISE", "redis://192.168.66.188:6379/0")
        monkeypatch.delenv("REDIS_URL", raising=False)
        assert hse_embed._lan_ip() == "192.168.66.188"

    def test_parse_redis_url_fallback(self, monkeypatch):
        monkeypatch.delenv("LAN_IP", raising=False)
        monkeypatch.delenv("REDIS_ADVERTISE", raising=False)
        monkeypatch.setenv("REDIS_URL", "redis://172.16.0.5:6379/0")
        assert hse_embed._lan_ip() == "172.16.0.5"

    def test_all_missing_defaults_local(self, monkeypatch):
        for k in ("LAN_IP", "REDIS_ADVERTISE", "REDIS_URL"):
            monkeypatch.delenv(k, raising=False)
        assert hse_embed._lan_ip() == "127.0.0.1"


class TestTagsOk:
    def test_unreachable_returns_false(self):
        import asyncio
        # 不可能有服务的端口——必须 False 不抛异常
        assert asyncio.run(
            hse_embed._tags_ok("http://127.0.0.1:19999", timeout=1)) is False

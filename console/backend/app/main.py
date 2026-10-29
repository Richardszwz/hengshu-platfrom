"""控制台后端主程序：API 聚合 + 前端静态托管（无状态，可多实例部署）。"""
from __future__ import annotations

import os
from pathlib import Path

import uvicorn
from fastapi import FastAPI

from . import deps, term
from .api import (
    audits,
    auth,
    dashboard,
    hse_embed,
    hse_rules,
    images,
    license_api,
    nodes,
    ops,
    rules,
    services,
    settings_api,
    tenants,
    users,
)
from .config import settings

app = FastAPI(title="衡枢 Console", version="0.1.0")


@app.on_event("startup")
async def _startup() -> None:
    deps.init(settings.redis_url)
    # T5：凭证主密钥未配置（HENGSHU_CRED_KEY / HENGSHU_CRED_KEY_FILE 均未设置
    # 且仍用内置 dev 默认值）→ 启动即报错，不静默降级
    from .crypto import assert_key_configured
    assert_key_configured()
    # 多用户：用户库为空时从 env 哈希种子 admin（幂等）
    from . import users_store
    from .api.settings_api import get_admin_hash
    r = deps.get()
    await users_store.seed_admin(r, await get_admin_hash(r), settings.admin_username)
    # AutoOps S0：健康档案落库循环（30s）
    import asyncio as _aio

    from .api import ops as _ops

    async def _ops_loop() -> None:
        t = _aio.create_task(_ops.collect_loop())
        t.add_done_callback(lambda _: None)
    await _ops_loop()


@app.on_event("shutdown")
async def _shutdown() -> None:
    await deps.close()


@app.get("/api/healthz")
async def healthz() -> dict:
    return {"ok": True, "service": "hengshu-console", "version": settings.platform_version}


for m in (auth, nodes, services, dashboard, tenants, rules, term, audits, settings_api, users,
          license_api, hse_rules, hse_embed, images, ops):
    app.include_router(m.router)

# 前端 SPA：打包产物由 Dockerfile 拷入 static/。
# 需要 history 路由回退（/login 等前端路径返回 index.html），不能只用 StaticFiles。
static_dir = Path(os.getenv("STATIC_DIR", settings.static_dir))
if static_dir.exists():
    from fastapi.responses import FileResponse

    _spa_index = static_dir / "index.html"

    @app.get("/{full_path:path}", include_in_schema=False)
    async def spa(full_path: str):
        candidate = (static_dir / full_path).resolve()
        if candidate.is_file() and candidate.is_relative_to(static_dir.resolve()):
            return FileResponse(candidate)
        # index.html 禁止缓存：防止发版后浏览器用旧 HTML 引用已不存在的旧 hash 资产
        return FileResponse(_spa_index, headers={"Cache-Control": "no-cache, must-revalidate"})


if __name__ == "__main__":
    uvicorn.run(app, host=settings.console_host, port=settings.console_port)

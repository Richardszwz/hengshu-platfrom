"""衡枢 Router：OpenAI 兼容 API 网关。

- POST /v1/chat/completions（含 stream=true SSE 透传）
- session_id 粘性路由：保 KV cache 前缀；实例失联自动迁移并重放历史
- API Key 鉴权（P0 演示单 key；P2 接多租户表）

P0 的 Mock 说明：模拟节点的 /v1/chat/completions 由 scripts/mock_agent.py 内置 HTTP
服务提供，Router 对上游完全按真实 vLLM/TGI 协议代理——与真机接入零差异。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
import uuid

import httpx
import redis.asyncio as aioredis
import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from pydantic import BaseModel

from .authcache import AuthCache
from .balancer import pick
from .config import settings
from .keys import EVENTS_KEY, STAT_REQ_KEY
from .registry import Instance, Registry
from .session import SessionStore
from .wal import UsageWal, replay_loop

log = logging.getLogger("router")

app = FastAPI(title="衡枢 Router", version="0.1.0")
_r: aioredis.Redis | None = None
_auth_cache = AuthCache(ttl=settings.auth_cache_ttl)
_wal: UsageWal | None = None


@app.on_event("startup")
async def _startup() -> None:
    global _redis, registry, sessions, _wal
    _redis = aioredis.from_url(settings.redis_url, decode_responses=True)
    registry = Registry(_redis)
    sessions = SessionStore(_redis)
    # 计量 WAL：Redis 挂时计量落本地文件，恢复后幂等补写（request_id 去重）
    _wal = UsageWal(settings.usage_wal_path
                    or os.path.join(settings.data_dir, "usage-wal.jsonl"))
    t = asyncio.create_task(replay_loop(_wal, _redis, settings.wal_replay_interval))
    t.add_done_callback(lambda *_: None)   # 持引用防 GC 提前回收后台任务
    # 平台级高级参数：redis 覆盖（系统设置面板可改，60s 生效，无需重启）
    t2 = asyncio.create_task(_cfg_override_loop(_redis))
    t2.add_done_callback(lambda *_: None)


async def _cfg_override_loop(r) -> None:
    """读 hs:settings:router_cfg 覆盖调度参数（scheduler_mode / v2 权重）。"""
    import json as _json
    while True:
        try:
            raw = await r.get("hs:settings:router_cfg")
            if raw:
                cfg = _json.loads(raw)
                if cfg.get("scheduler_mode") in ("v1", "v2", "shadow"):
                    settings.scheduler_mode = cfg["scheduler_mode"]
                for k_env, k_cfg in (("sched_v2_w_waiting", "sched_v2_w_waiting"),
                                     ("sched_v2_w_kv", "sched_v2_w_kv"),
                                     ("sched_v2_w_ttft", "sched_v2_w_ttft")):
                    if isinstance(cfg.get(k_cfg), (int, float)):
                        setattr(settings, k_env, float(cfg[k_cfg]))
        except Exception:
            pass
        await asyncio.sleep(60)


# ---------- 依赖 ----------

def redis() -> aioredis.Redis:
    assert _redis is not None
    return _redis


registry: Registry
sessions: SessionStore


def auth(authorization: str = Header(default="")) -> dict:
    """认证并返回租户上下文：admin key → 无限流；租户 key → hs:tokens 反查。
    （同步依赖内直接查 Redis——aioredis 是惰性连接，请求期同步调用不安全，
     故此处只做 admin 快速通道；租户通道由 chat() 异步二次校验。）"""
    token = authorization.removeprefix("Bearer ").strip()
    if token == settings.router_api_key:
        return {"tid": "", "tenant": "admin", "qps_limit": 0, "checked": True}
    return {"tid": "", "tenant": "", "qps_limit": 0, "checked": False, "token": token}


async def auth_tenant(ctx: dict) -> dict:
    """异步租户认证（auth 依赖的补全）：校验租户 key 并回读限额。
    Redis 降级：用进程内 LRU 缓存兜底（AUTH_CACHE_TTL）；缓存也没有 → 401（没见过的 key 不放行）。"""
    if ctx.get("checked"):
        return ctx
    token = ctx.get("token", "")
    if not token:
        raise HTTPException(401, "invalid api key")
    from redis.exceptions import RedisError
    r = redis()
    try:
        tid = await r.hget("hs:tokens", token)
        if not tid:
            raise HTTPException(401, "invalid api key")
        t = await r.hgetall(f"hs:tenant:{tid}")
        if not t:
            raise HTTPException(403, "tenant not found")
        allowed = {m.strip() for m in (t.get("allowed_models") or "").split(",") if m.strip()}
        ctx.update(tid=tid, tenant=t.get("name", tid),
                   qps_limit=int(t.get("qps_limit", "0")), checked=True,
                   allowed_models=allowed,
                   tpm_limit=int(t.get("tpm_limit", "0") or 0),
                   concurrency_limit=int(t.get("concurrency_limit", "0") or 0))
        _auth_cache.put(f"tok:{token}", ctx)   # 成功即缓存（降级期兜底）
        return ctx
    except (RedisError, OSError) as e:
        cached = _auth_cache.get(f"tok:{token}")
        if cached:
            cached["degraded"] = True
            log.warning("auth_degraded: Redis 不可用（%s），租户认证走 LRU 缓存", type(e).__name__)
            return cached
        raise HTTPException(401, "invalid api key (auth backend unavailable)") from e


async def _rate_ok(tid: str, limit: int) -> bool:
    """租户 QPS 滑动窗口（zset，1 秒窗）：超限额 → False。Redis 降级：放行（限流让位于可用性）。"""
    from redis.exceptions import RedisError
    r = redis()
    now = time.time()
    key = f"hs:rl:{tid}"
    try:
        async with r.pipeline() as p:
            p.zremrangebyscore(key, 0, now - 1.0)
            p.zadd(key, {f"{now}-{uuid.uuid4().hex[:8]}": now})
            p.zcard(key)
            p.expire(key, 5)
            _, _, cnt, _ = await p.execute()
        return cnt <= limit
    except (RedisError, OSError):
        log.warning("ratelimit_degraded: Redis 不可用，放行 %s", tid)
        return True


# ---------- T4 双维限流：TPM（token/min）+ 并发数；QPS 退居可选第三维 ----------
_CONC_LOCAL: dict[str, int] = {}     # Redis 降级时的进程内并发计数兜底


async def _tpm_check(tid: str, limit: int, est_in_tokens: int) -> tuple[bool, float]:
    """TPM 滑窗（60s）：窗口内已计 tokens + 本请求输入估算 ≤ limit 才放行。
    返回 (ok, retry_after_s)。滞后口径：输出 tokens 完成后才计入（业界同）。Redis 挂=放行。"""
    from redis.exceptions import RedisError
    now = time.time()
    key = f"hs:tpm:{tid}"
    try:
        async with redis().pipeline() as p:
            p.zremrangebyscore(key, 0, now - 60)
            p.zrange(key, 0, -1)
            _, members = await p.execute()
        used = sum(int(m.rsplit(":", 1)[1]) for m in members)   # member = {uuid}:{tokens}
        if used + est_in_tokens <= limit:
            return True, 0.0
        # retry_after：窗口内最早一条记录的到期时间
        oldest = await redis().zrange(key, 0, 0, withscores=True)
        wait = max(1.0, (oldest[0][1] + 60 - now)) if oldest else 60.0
        return False, round(wait, 1)
    except (RedisError, OSError):
        return True, 0.0


async def _tpm_record(tid: str, total: int) -> None:
    """请求完成后计入 TPM 窗口（member 带 tokens 数，检查期求和）。"""
    if not tid or total <= 0:
        return
    from redis.exceptions import RedisError
    try:
        now = time.time()
        async with redis().pipeline() as p:
            p.zadd(f"hs:tpm:{tid}", {f"{uuid.uuid4().hex[:10]}:{total}": now})
            p.expire(f"hs:tpm:{tid}", 120)
            await p.execute()
    except (RedisError, OSError):
        pass                                                # 降级：TPM 计量丢失可接受


async def _conc_acquire(tid: str, limit: int) -> bool:
    """并发占位：redis INCR 集中计数（多副本一致）；Redis 挂 → 进程内 dict 兜底。"""
    from redis.exceptions import RedisError
    try:
        key = f"hs:conc:{tid}"
        async with redis().pipeline() as p:
            p.incr(key)
            p.expire(key, 600)              # 防 DECR 泄漏：键 10min 无活动自清
            cur, _ = await p.execute()
        if cur > limit:
            await redis().decr(key)         # 超限 → 回退占位
            return False
        return True
    except (RedisError, OSError):
        cur = _CONC_LOCAL.get(tid, 0) + 1
        _CONC_LOCAL[tid] = cur
        if cur > limit:
            _CONC_LOCAL[tid] = cur - 1
            return False
        return True


async def _conc_release(tid: str) -> None:
    """并发释放（请求结束必调——非流式 return 前 / 流式 footer finally / 502 前）。"""
    from redis.exceptions import RedisError
    try:
        await redis().decr(f"hs:conc:{tid}")
    except (RedisError, OSError):
        pass
    if _CONC_LOCAL.get(tid, 0) > 0:         # 本地兜底计数同步释放（正常路径本地为 0 不动）
        _CONC_LOCAL[tid] -= 1


def _429(msg: str, dimension: str, retry_after: float) -> HTTPException:
    """结构化 429：响应体带 retry_after 与建议维度（任务书 T4 口径）。"""
    return HTTPException(429, detail={
        "message": msg, "type": "rate_limit",
        "dimension": dimension, "retry_after": retry_after})


async def _record_usage(tid: str, usage: dict, request_id: str = "", model: str = "") -> None:
    """计量：usage {prompt_tokens, completion_tokens} → 三字段同写：
    tokens_in_total / tokens_out_total（拆分，内部结算口径）+ tokens_total（=in+out，旧字段兼容）。
    model 非空时同步写模型维度：hs:musage:{model}.total 累计 + hs:musage24:{model} zset（24h 滑窗）。
    Redis 降级：写本地 WAL（按行 JSON），恢复后后台幂等补写（request_id 去重）。"""
    if not tid and not model:
        return
    from redis.exceptions import RedisError
    pt = int(usage.get("prompt_tokens") or 0)
    ct = int(usage.get("completion_tokens") or 0)
    if pt + ct <= 0:
        return
    try:
        async with redis().pipeline() as p:
            if tid:
                p.hincrby(f"hs:tenant:{tid}", "tokens_in_total", pt)
                p.hincrby(f"hs:tenant:{tid}", "tokens_out_total", ct)
                p.hincrby(f"hs:tenant:{tid}", "tokens_total", pt + ct)   # 旧字段兼容（console/前端在读）
            if model:
                p.hincrby(f"hs:musage:{model}", "total", pt + ct)
                p.zadd(f"hs:musage24:{model}", {f"{uuid.uuid4().hex[:10]}:{pt + ct}": time.time()})
                p.expire(f"hs:musage24:{model}", 90000)                # 25h 兜底自清
            await p.execute()
    except (RedisError, OSError):
        if _wal is not None:
            _wal.append(request_id or uuid.uuid4().hex, tid, usage)
            log.warning("usage_degraded: 计量落 WAL（%s +%d tokens）", tid, pt + ct)


# ---------- 前缀亲和（ENT affinity，Dynamo KV-aware 思路的轻量版） ----------
_caps_cache: tuple[float, set[str]] = (0.0, set())


async def _engine_caps() -> set[str]:
    """从已激活 license 读引擎能力位（60s 缓存；license 由 console 激活时验签，可信）。"""
    global _caps_cache
    now = time.time()
    if now - _caps_cache[0] < 60:
        return _caps_cache[1]
    try:
        raw = await redis().get("hs:license:file")
        caps = set((json.loads(raw).get("engine") or {}).get("caps") or []) if raw else set()
    except Exception:
        caps = _caps_cache[1]  # 抖动用旧缓存
    _caps_cache = (now, caps)
    return caps


async def _engine_edition() -> str:
    """当前引擎档位（STD/PRO/ENT；无 license 视为 STD）。"""
    try:
        raw = await redis().get("hs:license:file")
        return ((json.loads(raw).get("engine") or {}).get("edition") or "STD") if raw else "STD"
    except Exception:
        return "STD"


async def _has_image_route() -> bool:
    """图像路由（/v1/images/* + chat→image 桥接）= PRO/ENT 能力。
    按 edition 兜底——已签发旧证的 caps 快照无 image_route 位，档位语义兼容。"""
    if "image_route" in await _engine_caps():
        return True
    return await _engine_edition() in ("PRO", "ENT")


async def _is_image_model(model: str) -> bool:
    """目标模型是否为图像服务（查 console 的服务规格 hs:svcspec:*:{model} kind=image）。
    图像池空时回退判定用——宁可 503 也不让文本模型伪造生图结果。"""
    try:
        async for k in redis().scan_iter(f"hs:svcspec:*:{model}"):
            if await redis().hget(k, "kind") == "image":
                return True
    except Exception:
        pass
    return False


def _prefix_hash(messages: list[dict]) -> str:
    """前缀指纹：首条消息前 64 字符 sha1——同前缀请求大概率共享 KV cache block。"""
    if not messages:
        return ""
    first = messages[0].get("content") or ""
    if isinstance(first, list):
        first = " ".join(str(b.get("text", "")) for b in first if isinstance(b, dict))
    first = str(first)[:64]
    if len(first) < 16:      # 太短的前缀没有亲和价值
        return ""
    return hashlib.sha1(first.encode(), usedforsecurity=False).hexdigest()[:16]


# ---------- OpenAI 兼容 ----------

class ChatReq(BaseModel):
    model: str = "auto"  # 缺省/"auto"/"*" → 全自动：规则命中走规则，否则全池按负载挑实例
    messages: list[dict]
    session_id: str | None = None
    stream: bool = False
    temperature: float | None = None
    max_tokens: int | None = None
    type: str | None = None  # 规则路由：类型直达（hs:rules 映射），缺省按 model


class ImageReq(BaseModel):
    """OpenAI 图像生成标准（/v1/images/generations），直通 kind=image 服务实例。"""
    model: str = ""            # 空=任一图像服务；指定则锁该模型实例
    prompt: str
    n: int = 1
    size: str | None = None
    response_format: str | None = None


@app.post("/v1/images/generations")
async def images(req: ImageReq, ctx: dict = Depends(auth)) -> Response:
    ctx = await auth_tenant(ctx)
    # 图像路由为 PRO/ENT 能力（STD 只做对话类路由）
    if not await _has_image_route():
        raise HTTPException(403, "图像生成路由为 PRO/ENT 引擎能力（当前 STD）——升级 License 后开通")
    if ctx["qps_limit"] > 0 and not await _rate_ok(ctx["tid"], ctx["qps_limit"]):
        raise _429(f"租户 '{ctx['tenant']}' QPS 超限（{ctx['qps_limit']}/s）", "qps", 1.0)
    pool = await registry.image_instances(req.model)
    # 租户白名单同样约束图像服务
    allowed = ctx.get("allowed_models") or set()
    if allowed:
        pool = [c for c in pool if c.model in allowed]
    if not pool:
        raise HTTPException(503, "no live image instance"
                                 + (f" for model '{req.model}'" if req.model else "（无图像生成服务在线）"))
    inst = pick(pool, None)
    payload = req.model_dump(exclude_none=True)
    try:
        async with httpx.AsyncClient(timeout=settings.upstream_timeout, trust_env=False) as c:
            resp = await c.post(f"{inst.url}/v1/images/generations", json=payload)
        body = resp.json()
        if isinstance(body, dict):
            body["instance"] = inst.inst_id
        return JSONResponse(body, status_code=resp.status_code)
    except (httpx.HTTPError, json.JSONDecodeError, OSError) as e:
        raise HTTPException(502, f"image upstream {inst.inst_id}: {type(e).__name__} {e}") from e


@app.get("/healthz")
async def healthz() -> dict:
    return {"ok": True, "version": "1.3.0"}


@app.get("/v1/models")
async def models(_: None = Depends(auth)) -> dict:
    names = await registry.all_models()
    return {"object": "list",
            "data": ([{"id": "auto", "object": "model", "created": 0,
                       "owned_by": "hengshu", "description": "不指定模型：按负载自动选择"}]
                     + [{"id": n, "object": "model", "created": 0, "owned_by": "hengshu"}
                        for n in names])}


async def resolve_model(model: str, rule_type: str | None) -> str:
    """规则路由：type 命中 hs:rules 映射则改写目标模型（可单测）。

    model 缺省/auto/* 表示不指定：规则命中 → 映射模型；否则原样返回 'auto'
    （chat 里对 auto 走全池负载选择）。
    """
    if rule_type:
        from redis.exceptions import RedisError
        try:
            mapped = await redis().hget("hs:rules", rule_type)
        except (RedisError, OSError):
            mapped = None               # 降级：规则路由失效，按原模型走
        if mapped:
            return mapped
    return model


def _msg_text(content) -> str:
    """OpenAI 消息 content 可能是 str 或多模态块列表——统一抽文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content
                        if isinstance(b, dict) and b.get("type") == "text")
    return ""


# 短确认/延续类消息：本身无路由信号，单看它会丢上下文路由（「要的」实录）
_ACK_RE = re.compile(
    r"^(要[的呀啊]?|好[的吧呀嘞啊]?|可以|行|嗯+[啊呜]?|哦+|对[的啊]?|是的|继续|接着|"
    r"再来(一?[遍次个])?|ok(ay)?|yes|yep|sure|go|改(一下)?|试试|明白|收到|来吧|用|就这样|"
    r"重新(输出|生成|写|来|说)(一?[遍次])?|重写|重说|复述|再说(一?[遍次])|"
    r"换(一下|一个|种)|再试(一次|下)?)[。！!.,，\s~…]*$",
    re.IGNORECASE)


def _is_short_ack(text: str) -> bool:
    t = text.strip()
    return len(t) <= 12 and bool(_ACK_RE.match(t))


def _route_prompt(messages: list[dict]) -> tuple[str, bool]:
    """路由判断用 prompt：最后一条 user 消息；若是短确认类（无信号），
    回看历史找最近的实质性 user 提问继承（多轮对话路由连续性）。"""
    last_idx = -1
    prompt = ""
    for i in range(len(messages) - 1, -1, -1):
        if messages[i].get("role") == "user":
            last_idx = i
            prompt = _msg_text(messages[i].get("content"))
            break
    if prompt and not _is_short_ack(prompt):
        return prompt, False
    for j in range(last_idx - 1, -1, -1):
        if messages[j].get("role") == "user":
            prev = _msg_text(messages[j].get("content"))
            if prev.strip() and not _is_short_ack(prev):
                return prev, True
    return prompt, False


async def hse_decide(messages: list[dict]) -> tuple[str | None, str | None]:
    """调 HSE 引擎取路由决策；引擎未配置/失联/未命中 → (None, None)（降级默认池）。

    返回 (model, tier)：model 优先；tier 走档位池，档位无实例回退全池。
    """
    if not settings.hse_url:
        return None, None
    prompt, inherited = _route_prompt(messages)
    if inherited:
        log.info("route inherit: 末条 user 消息为短确认类（无路由信号），"
                 "路由判断改用历史中最近的实质提问：%r", prompt[:60])
    all_text = "\n".join(_msg_text(m.get("content")) for m in messages)
    body = {"prompt": prompt, "all_text": all_text,
            "ctx_tokens": max(1, len(all_text) // 4),
            "hints": {"inherited": inherited}}
    try:
        async with httpx.AsyncClient(timeout=settings.hse_timeout, trust_env=False) as c:
            d = (await c.post(f"{settings.hse_url}/v1/route-decision", json=body)).json()
        if d.get("degraded"):
            return None, None
        dec = d.get("decision") or {}
        return dec.get("model"), dec.get("tier")
    except Exception as e:
        logging.getLogger("hengshu.router").warning("hse_decide 失败（降级默认池）: %s: %s", type(e).__name__, e)
        return None, None  # 引擎失联/超时 → 默认池（fail-open）


async def _bridge_fetch(inst, model: str, prompt: str) -> str:
    """调图像实例出图，返回 b64_png。失败抛 HTTPException。"""
    try:
        async with httpx.AsyncClient(timeout=settings.upstream_timeout, trust_env=False) as c:
            resp = await c.post(f"{inst.url}/v1/images/generations",
                                json={"model": model, "prompt": prompt})
        body = resp.json()
    except (httpx.HTTPError, json.JSONDecodeError, OSError) as e:
        raise HTTPException(502, f"image bridge upstream {inst.inst_id}: {type(e).__name__} {e}") from e
    data = body.get("data") or []
    if resp.status_code != 200 or not data or not data[0].get("b64_json"):
        raise HTTPException(502, f"image bridge upstream {inst.inst_id}: HTTP {resp.status_code} {str(body)[:200]}")
    return data[0]["b64_json"]


# 外部平台注入的上下文标记（WorkBuddy 实测已见三种）分两类处理：
# ① 垃圾块（<system-reminder>/<craft_mode> 等）——内容全是注入物，整块剥
# ② 包裹标签（<user-query>真实提示词</user-query> 等）——只剥标签，保留内容
_JUNK_BLOCK_RE = re.compile(
    r"<(system-reminder|craft_mode|system_context|instructions|context-reminder)(?:\s[^>]*)?>.*?</\1>",
    re.IGNORECASE | re.DOTALL)
_TAG_ONLY_RE = re.compile(r"</?[a-zA-Z][a-zA-Z0-9_-]*(?:\s[^>]*)?>", re.IGNORECASE)


def _clean_prompt(text: str) -> str:
    prev = None
    t = text
    while prev != t:                      # 嵌套垃圾块迭代剥
        prev = t
        t = _JUNK_BLOCK_RE.sub(" ", t)
    t = _TAG_ONLY_RE.sub(" ", t)          # 其余标签只剥标记，内容留下
    return re.sub(r"\s+", " ", t).strip()


def _md_alt(text: str, limit: int = 60) -> str:
    """markdown 图片 alt 文本净化：方括号/括号会截断图片语法（WorkBuddy 渲染失败实录）。"""
    t = re.sub(r"[\[\]()]", " ", text)
    return re.sub(r"\s+", " ", t).strip()[:limit]


async def _bridge_content(model: str, prompt: str, b64: str, base_url: str) -> str:
    """图片暂存本地文件（1h 惰性过期），content 用 URL markdown——data-URI 是 MB 级文本，
    聊天前端（Hermes/workbuddy）不渲染且直接铺成乱码；redis 存 MB 级字符串会撞
    redis-py RESP 解析 chunk limit，故走文件。URL 形式所有 markdown 前端通吃。"""
    import base64 as _b64
    import pathlib as _pl

    img_id = uuid.uuid4().hex
    d = _pl.Path(os.getenv("IMG_CACHE_DIR") or os.path.join(settings.data_dir, "imgcache"))
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{img_id}.png").write_bytes(_b64.b64decode(b64))
    clean = _clean_prompt(prompt)
    # 文字行保底：前端不渲染 markdown 图时至少可见生成事实与直链（workbuddy 实测会吞图）
    return (f"已生成图片（{clean[:40]}）：\n\n"
            f"![{_md_alt(clean)}]({base_url}/v1/images/files/{img_id}.png)\n\n"
            f"直链：{base_url}/v1/images/files/{img_id}.png")


@app.get("/v1/images/files/{img_id}.png")
async def image_file(img_id: str) -> Response:
    """桥接图片暂存下载（随机 id 即能力凭证——<img> 标签带不了 Authorization 头）。"""
    import pathlib as _pl

    if not img_id.isalnum() or len(img_id) > 40:
        raise HTTPException(404, "not found")
    p = _pl.Path(os.getenv("IMG_CACHE_DIR") or os.path.join(settings.data_dir, "imgcache")) / f"{img_id}.png"
    if not p.exists() or time.time() - p.stat().st_mtime > 3600:
        raise HTTPException(404, "图片已过期（暂存 1 小时）")
    # CORS 放开：外部聊天前端（WorkBuddy 等）的 webview 若用 fetch/canvas 加载内联图，
    # 无 Access-Control-Allow-Origin 会被浏览器拦截导致图片不渲染（仅显示 alt 文本）
    return Response(content=p.read_bytes(), media_type="image/png",
                    headers={"Access-Control-Allow-Origin": "*",
                             "Cache-Control": "public, max-age=3600"})


async def _bridge_stream(inst, model: str, prompt: str, base_url: str, sid: str):
    """流式桥接：出图等待期每 15s 发 SSE 心跳注释行（防流式前端空闲超时
    「已取消」——workbuddy 实测 1m28s 零输出被取消），完成后单 chunk 全量图 + stop + DONE。"""
    import asyncio as _aio

    msg_id = f"chatcmpl-img-{uuid.uuid4().hex[:12]}"
    created = int(time.time())
    task = _aio.create_task(_bridge_fetch(inst, model, prompt))
    while not task.done():
        try:
            await _aio.wait_for(_aio.shield(task), timeout=15)
        except TimeoutError:  # asyncio.TimeoutError 即此别名（3.11+），wait_for 用
            yield ": keepalive\n\n"   # SSE 注释行：客户端忽略内容但连接保持活跃
    try:
        b64 = task.result()
    except HTTPException as e:
        err = {"error": {"message": e.detail, "code": e.status_code}}
        yield f"data: {json.dumps(err, ensure_ascii=False)}\n\ndata: [DONE]\n\n"
        return
    content = await _bridge_content(model, prompt, b64, base_url)
    await sessions.bind(sid, model, inst.inst_id)   # 会话分布计入图像模型（流式）
    try:
        await redis().incr(STAT_REQ_KEY)
    except Exception:
        pass                            # 降级：统计丢失可接受
    chunk1 = {"id": msg_id, "object": "chat.completion.chunk", "created": created,
              "model": model,
              "choices": [{"index": 0, "delta": {"role": "assistant", "content": content},
                           "finish_reason": None}]}
    chunk2 = {"id": msg_id, "object": "chat.completion.chunk", "created": created,
              "model": model,
              "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
              "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}}
    yield f"data: {json.dumps(chunk1, ensure_ascii=False)}\n\n"
    yield f"data: {json.dumps(chunk2, ensure_ascii=False)}\n\ndata: [DONE]\n\n"


async def _chat_image_bridge(req: ChatReq, model: str, img_pool: list, ctx: dict,
                             base_url: str, sid: str) -> Response:
    """chat→image 桥接：对话请求被规则路由到图像模型 → 出图，以 chat completion 格式返回。

    prompt 取最后一条 user 消息文本；图片以暂存 URL 内联（前端 markdown 直接渲染）。
    stream=true 时返回 SSE（含出图等待期心跳）。
    """
    last_user = next((m for m in reversed(req.messages) if m.get("role") == "user"), None)
    prompt = _clean_prompt(_msg_text(last_user.get("content")) if last_user else "")
    if not prompt.strip():
        raise HTTPException(400, "图像生成桥接需要非空 user 提示词")
    inst = pick(img_pool, None)
    if req.stream:
        return StreamingResponse(_bridge_stream(inst, model, prompt, base_url, sid),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
    b64 = await _bridge_fetch(inst, model, prompt)
    content = await _bridge_content(model, prompt, b64, base_url)
    await sessions.bind(sid, model, inst.inst_id)   # 会话分布计入图像模型（非流式）
    try:
        await redis().incr(STAT_REQ_KEY)
    except Exception:
        pass                            # 降级：统计丢失可接受
    return JSONResponse({
        "id": f"chatcmpl-img-{uuid.uuid4().hex[:12]}",
        "object": "chat.completion",
        "created": int(time.time()),
        "model": model,
        "instance": inst.inst_id,
        "choices": [{"index": 0, "finish_reason": "stop",
                     "message": {"role": "assistant", "content": content}}],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    })


@app.post("/v1/chat/completions")
async def chat(req: ChatReq, request: Request,
               x_session_id: str | None = Header(default=None),
               x_type: str | None = Header(default=None),
               ctx: dict = Depends(auth)) -> Response:
    ctx = await auth_tenant(ctx)
    sid = x_session_id or req.session_id or uuid.uuid4().hex
    request_id = uuid.uuid4().hex          # 计量 WAL 幂等去重键
    from redis.exceptions import RedisError
    try:
        await redis().incr(STAT_REQ_KEY)  # QPS 统计：由控制台按时间差分
        # 请求时间戳流（控制台算滑动窗口 QPS——瞬时差分在稀疏流量下恒为 0）
        _r0 = redis()
        await _r0.rpush("hs:stat:reqts", str(time.time()))
        await _r0.ltrim("hs:stat:reqts", -6000, -1)  # 10s 窗 QPS 上限 600/s（原 600 条=60 QPS 天花板，压测必撞）
    except (RedisError, OSError):
        log.warning("stats_degraded: Redis 不可用，QPS 统计跳过")
    # 规则路由：X-Type / body.type 命中 hs:rules 映射表则改写目标模型
    rule_type = x_type or req.type
    model = await resolve_model(req.model, rule_type)
    # HSE 智能路由：接口类型未命中且未指定模型时，问引擎（引擎失联自动降级）
    decided: str | None = None
    decided_tier: str | None = None
    if model in ("", "auto", "*"):
        decided, decided_tier = await hse_decide(req.messages)
        if decided:
            model = decided
    if model in ("", "auto", "*"):
        if decided_tier:
            candidates = await registry.tier_instances(decided_tier)
            if not candidates:
                # 档位无在线实例 → 回退全池（引擎决策是建议不是命令）
                candidates = await registry.all_instances()
        else:
            candidates = await registry.all_instances()   # 不指定模型：全池按负载挑
        if not candidates:
            raise HTTPException(503, "no live instance in cluster"
                                     + (f" (type '{rule_type}' 无规则映射)" if rule_type else ""))
    else:
        candidates = await registry.candidates(model)
        # chat→image 桥接：规则/引擎把对话路由到「仅 image 实例」的模型 →
        # 直接调图像服务出图，以 chat completion 格式返回（markdown 内联图）。
        # 解决「关键词规则命中 Qwen-Image 但 image kind 不在对话池 → 回退被 chat 模型接住」
        if not candidates:
            img_pool = await registry.image_instances(model)
            if img_pool and not await _has_image_route():
                # STD：客户意图明确是图像模型 → 清晰 403，不静默回退 chat 池
                raise HTTPException(403, f"规则路由目标 '{model}' 是图像服务；图像路由为 "
                                         f"PRO/ENT 引擎能力（当前 STD）——升级 License 后开通")
            if img_pool:
                allowed0 = ctx.get("allowed_models") or set()
                if allowed0:
                    img_pool = [c for c in img_pool if c.model in allowed0]
                if img_pool:
                    return await _chat_image_bridge(req, model, img_pool, ctx,
                                                    str(request.base_url).rstrip("/"), sid)
        # HSE 指定的模型无在线实例 → 回退全池（引擎决策是建议不是命令）
        if not candidates and decided:
            # 图像模型目标且图像池空 → 503 不回退：落到文本模型会伪造「已生成图片+直链」
            # （17:24 实录：S1 重启窗口期桥接落空，Qwen3-8B 模仿历史桥接格式编造假直链）
            if await _is_image_model(model):
                raise HTTPException(503, f"图像服务 '{model}' 当前无在线实例（节点重启/服务启动中）"
                                         f"——稍后重试；不回退文本模型（会伪造生图结果）")
            candidates = await registry.all_instances()
            # 决策≠落点必须在事件流留痕——否则运维看到「命中 27B」却不知道实际去了 8B
            await _event("WARN", f"route ▸ 引擎决策 '{decided}' 无在线实例，回退全池（{len(candidates)} 实例）；sess#{sid[:8]}")
            model = "auto"
    if not candidates:
        raise HTTPException(503, f"model '{model}' has no live instance"
                                 + (f" (type '{rule_type}' 映射)" if rule_type and model != req.model else ""))

    # 租户模型白名单（ENT 多租户隔离）：过滤出该租户被授权的实例
    allowed = ctx.get("allowed_models") or set()
    if allowed:
        candidates = [c for c in candidates if c.model in allowed]
        if not candidates:
            raise HTTPException(403, f"租户 '{ctx['tenant']}' 未被授权使用模型 "
                                     f"'{model}'（白名单: {', '.join(sorted(allowed))}）")
        # 白名单兜底后对外模型名以实际实例为准
        model = candidates[0].model if model in ("", "auto", "*") else model

    # 租户限流（T4 双维：TPM + 并发；QPS 保留为可选第三维，默认不启用；admin key 无限额）
    # 位置刻意在「候选确定之后、上游调用之前」：早期 503/403 分支不占并发位，无泄漏路径。
    conc_held = False
    tid0 = ctx["tid"]
    if tid0:
        cl = ctx.get("concurrency_limit", 0)
        if cl > 0:
            conc_held = await _conc_acquire(tid0, cl)
            if not conc_held:
                raise _429(f"租户 '{ctx['tenant']}' 并发超限（上限 {cl}）——稍后重试",
                           "concurrency", 2.0)
        if ctx.get("tpm_limit", 0) > 0:
            est_in = max(1, sum(len(_msg_text(m.get("content"))) for m in req.messages) // 4)
            ok, wait = await _tpm_check(tid0, ctx["tpm_limit"], est_in)
            if not ok:
                if conc_held:
                    await _conc_release(tid0)
                raise _429(f"租户 '{ctx['tenant']}' TPM 超限（{ctx['tpm_limit']} tokens/min）",
                           "tpm", wait)
        if ctx["qps_limit"] > 0 and not await _rate_ok(tid0, ctx["qps_limit"]):
            if conc_held:
                await _conc_release(tid0)
            raise _429(f"租户 '{ctx['tenant']}' QPS 超限（{ctx['qps_limit']}/s）", "qps", 1.0)

    bound = await sessions.get_binding(sid)
    # 粘性校验：绑定写的是真实落点模型（auto 接入也会绑定具体模型）——
    # 指定模型须精确相等；auto/* 视为「跟随既有绑定」（粘性不因 auto 失效）
    bound_id = bound[1] if bound and (bound[0] == model or model in ("", "auto", "*")) else None
    if bound_id and all(i.inst_id != bound_id for i in candidates):
        bound_id = None                       # 原实例已死 → 迁移

    # 前缀亲和（ENT affinity）：同前缀请求优先回原实例（KV cache 命中概率高）
    phash = ""
    if "affinity" in await _engine_caps():
        phash = _prefix_hash(req.messages)
        if phash:
            try:
                aff = await redis().get(f"hs:affinity:{phash}")
            except (RedisError, OSError):
                aff = None                  # 降级：无亲和，按负载走
            if aff and any(c.inst_id == aff for c in candidates):
                candidates = (  # 亲和实例置顶（pick 在同负载下取前）
                    [c for c in candidates if c.inst_id == aff]
                    + [c for c in candidates if c.inst_id != aff])

    payload = {"model": model, "messages": req.messages,
               "stream": req.stream}
    if req.stream:
        # 让 vLLM/OpenAI 兼容上游在末块回传 usage（流式计量用）
        payload["stream_options"] = {"include_usage": True}
    if req.temperature is not None:
        payload["temperature"] = req.temperature
    if req.max_tokens is not None:
        payload["max_tokens"] = req.max_tokens

    last_err: str | None = None
    tried: set[str] = set()
    for _attempt in range(settings.max_retry + 1):
        pool = [i for i in candidates if i.inst_id not in tried]
        if not pool:
            break
        inst = pick(pool, bound_id)
        # shadow 模式：v1 已生效，v2 同步计算并记录（多候选才有比较意义）
        if settings.scheduler_mode == "shadow" and len(pool) > 1:
            from .balancer import shadow_record
            try:
                await shadow_record(redis(), uuid.uuid4().hex[:12], pool, inst, bound_id)
            except Exception:
                pass                     # 降级：shadow 记录丢失可接受
        tried.add(inst.inst_id)
        # 上游真实模型名：实例注册的 served_model 优先（服务名 ≠ vllm --served-model-name 时改写，防上游 404）
        payload["model"] = inst.served_model or inst.model
        try:
            resp = await _proxy(inst, payload, req.stream)
            await sessions.bind(sid, inst.model, inst.inst_id)  # 写真实落点模型（会话分布按真实模型聚合，不再显示 auto）
            await sessions.append_history(sid, req.messages)
            if phash:  # 亲和回写（30min TTL，随流量滚动）
                try:
                    await redis().setex(f"hs:affinity:{phash}", 1800, inst.inst_id)
                except (RedisError, OSError):
                    pass                   # 降级：亲和不记，下请求按负载走
            # 注：不再逐请求写 route ▸ 事件——每秒数十条会把审计/告警淹出环形缓冲
            # Redis 降级标记汇总：快照路由 / 粘性失效 / 鉴权走缓存 → 响应头暴露
            degraded_hdr = {}
            if registry.degraded or sessions.degraded or ctx.get("degraded"):
                marks = []
                if registry.degraded:
                    marks.append("registry_snapshot")
                if sessions.degraded:
                    marks.append("sticky")
                if ctx.get("degraded"):
                    marks.append("auth")
                degraded_hdr["X-Hengshu-Degraded"] = ",".join(marks)
            if not req.stream:
                body = json.loads(resp)
                body["session_id"] = sid
                body["instance"] = inst.inst_id
                usage0 = body.get("usage")
                await _record_usage(tid0, usage0, request_id, model=inst.model)
                if usage0:
                    await _tpm_record(tid0, int(usage0.get("prompt_tokens") or 0)
                                      + int(usage0.get("completion_tokens") or 0))
                if conc_held:
                    await _conc_release(tid0)
                return JSONResponse(body, headers=degraded_hdr)
            return StreamingResponse(
                _sse_with_footer(resp, sid, inst.inst_id, tid0, request_id,
                                 conc_tid=tid0 if conc_held else "", model=inst.model),
                media_type="text/event-stream",
                headers=degraded_hdr,
            )
        except httpx.HTTPStatusError as e:
            sc = e.response.status_code
            if 400 <= sc < 500 and sc not in (408, 429):
                # 上游 4xx=客户端错误（上下文超长/参数非法等）——不是实例故障：
                # 不重试不 502，原样透传状态码+错误体，客户端能看到真因
                # （此前 400 被当实例失败重试耗尽后 502「服务暂时不可用」，真因被埋）
                if conc_held:
                    await _conc_release(tid0)
                try:
                    ebody = e.response.json()
                except Exception:
                    ebody = {"error": {"message": e.response.text[:500]}}
                log.warning("upstream 4xx passthrough %s: HTTP %d", inst.inst_id, sc)
                return JSONResponse(ebody, status_code=sc)
            last_err = f"{inst.inst_id}: {type(e).__name__} {e}"
            log.warning("retry away from %s: %r (payload messages=%d, stream=%s)",
                        inst.inst_id, e, len(payload.get("messages", [])), req.stream)
            await _event("WARN", f"retry ▸ sess#{sid[:8]} away from {inst.inst_id} ({type(e).__name__} {e})")
            hist = await sessions.history(sid)
            payload["messages"] = hist + req.messages if hist else req.messages
            continue
        except (httpx.HTTPError, json.JSONDecodeError, OSError) as e:  # OSError 覆盖 ConnectionResetError 等裸网络异常
            last_err = f"{inst.inst_id}: {type(e).__name__} {e}"
            log.warning("retry away from %s: %r (payload messages=%d, stream=%s)",
                        inst.inst_id, e, len(payload.get("messages", [])), req.stream)
            await _event("WARN", f"retry ▸ sess#{sid[:8]} away from {inst.inst_id} ({type(e).__name__} {e})")
            # 迁移：重放历史给下一实例
            hist = await sessions.history(sid)
            payload["messages"] = hist + req.messages if hist else req.messages
            continue

    if conc_held:                        # 重试全灭：并发占位必须还（防泄漏）
        await _conc_release(tid0)
    raise HTTPException(502, f"all instances failed. last: {last_err}")


async def _proxy(inst: Instance, payload: dict, stream: bool):
    """非流式→收全 JSON；流式→收紧成功判定点：读到首个 SSE 数据行才算上游出活。
    首 token 前的异常（连接拒/5xx/超时）在此抛出——调用方按可迁移重试处理，
    且此刻客户端未收到任何字节，迁移不会重复下发。"""
    client = httpx.AsyncClient(timeout=settings.upstream_timeout, trust_env=False)  # 集群内网流量不走系统代理
    if not stream:
        async with client:                           # 非流式用完即关（此前泄漏 client，GC 兜底挂 CLOSE_WAIT）
            r = await client.post(f"{inst.url}/v1/chat/completions", json=payload)
            r.raise_for_status()
            return r.text
    resp_it = client.stream("POST", f"{inst.url}/v1/chat/completions", json=payload)
    sse = _SSE(client, resp_it)
    try:
        sse.head = await sse.read_head()   # 读到首行才算成功；异常向上抛=可重试
    except Exception:
        await sse.aclose()               # 预读失败必须清理半开连接（此前泄漏 client/stream context）
        raise
    return sse


class _SSE:
    """流式上游句柄：迭代 yield SSE 行，关闭时释放连接。
    first_token_sent：首个 data 数据行是否已下发——下发后禁止迁移（客户端已收内容，重试会拼接乱码）。"""

    def __init__(self, client: httpx.AsyncClient, it):
        self.client, self.it = client, it
        self.first_token_sent = False
        self.head = ""                    # read_head 预读的首 chunk（由转发器先吐）
        self._resp = None
        self._line_it = None

    async def read_head(self) -> str:
        """读到首个 SSE 行（带换行返回；空流返回 ""）。
        此方法内的一切异常=上游未出活，可安全迁移。"""
        self._resp = await self.it.__aenter__()
        self._resp.raise_for_status()
        self._line_it = self._resp.aiter_lines()
        try:
            line = await self._line_it.__anext__()
        except StopAsyncIteration:
            return ""
        self._mark(line)
        return line + "\n"

    def _mark(self, line: str) -> None:
        if line.startswith("data:") and line.strip() != "data: [DONE]":
            self.first_token_sent = True

    def __aiter__(self):
        return self._gen()

    async def aclose(self) -> None:
        """显式清理（预读失败路径用；正常迭代由 _gen 的 finally 释放）。"""
        try:
            if self._resp is not None:
                await self.it.__aexit__(None, None, None)
        finally:
            await self.client.aclose()

    async def _gen(self):
        try:
            if self._resp is None:
                self._resp = await self.it.__aenter__()
                self._resp.raise_for_status()
                self._line_it = self._resp.aiter_lines()
            async for line in self._line_it:
                self._mark(line)
                yield line + "\n"
        finally:
            if self._resp is not None:
                await self.it.__aexit__(None, None, None)
            await self.client.aclose()


async def _sse_with_footer(sse: _SSE, sid: str, inst_id: str, tid: str = "",
                           request_id: str = "", conc_tid: str = "", model: str = ""):
    usage_seen: dict = {}
    if sse.head:                       # 预读的首 chunk 先吐（计量也扫）
        chunks = [sse.head]
    else:
        chunks = []
    try:
        async for chunk in sse:
            chunks.append(chunk)
            for c in chunks:
                # 流式计量：vLLM/OpenAI 在 stream_options.include_usage 下于末块返回 usage
                if '"usage"' in c and '"prompt_tokens"' in c:
                    for ln in c.splitlines():
                        if ln.startswith("data: ") and '"usage"' in ln:
                            try:
                                usage_seen = json.loads(ln[6:]).get("usage") or {}
                            except json.JSONDecodeError:
                                pass
                yield c
            chunks.clear()
    except (httpx.HTTPError, OSError) as e:
        # 首 token 已下发后上游断流：禁止迁移（客户端已收内容，重试会拼接乱码）——
        # 向客户端发 OpenAI 兼容 SSE error 事件后正常关闭
        log.warning("stream interrupted from %s after first_token_sent=%s: %r",
                    inst_id, sse.first_token_sent, e)
        await _event("WARN", f"stream ▸ sess#{sid[:8]} 上游 {inst_id} 出流后中断（{type(e).__name__}）——已通知客户端可重试")
        err = {"error": {"message": f"上游实例 {inst_id} 流式中断（{type(e).__name__}），本次响应不完整，请重试",
                         "type": "upstream_interrupted", "retryable": True}}
        yield f"data: {json.dumps(err, ensure_ascii=False)}\n\n"
        yield "data: [DONE]\n\n"
        return
    finally:
        # T4 释放路径：并发占位必还 + TPM 滞后计量（有 usage 才计）
        if conc_tid:
            await _conc_release(conc_tid)
        if usage_seen:
            await _tpm_record(tid, int(usage_seen.get("prompt_tokens") or 0)
                              + int(usage_seen.get("completion_tokens") or 0))
    if usage_seen:
        await _record_usage(tid, usage_seen, request_id, model=model)
    yield f"data: {json.dumps({'hengshu_meta': {'session_id': sid, 'instance': inst_id}})}\n\n"


async def _event(level: str, msg: str) -> None:
    r = redis()
    line = json.dumps({"ts": round(time.time(), 3), "level": level, "msg": msg},
                      ensure_ascii=False)
    try:
        async with r.pipeline() as p:
            p.rpush(EVENTS_KEY, line)
            p.ltrim(EVENTS_KEY, -200, -1)
            await p.execute()
    except Exception:
        log.info("event(dropped, redis down) [%s] %s", level, msg)   # 降级：事件丢失，日志留痕


if __name__ == "__main__":
    uvicorn.run(app, host=settings.router_host, port=settings.router_port)

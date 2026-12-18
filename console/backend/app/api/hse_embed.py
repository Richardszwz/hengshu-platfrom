"""语义引擎（embedding）一键部署：本机或集群节点，Ollama 框架。

设计：客户选目标（本机=console 所在机 / 在线节点）→ 自动检测/安装 Ollama →
自动 pull 模型 → 自动起服务 → 写 hs:hse:config.embedding_url 接入 HSE。
部署是长任务（拉模型数 GB），后台执行，进度写事件流；凭证只用于本次部署不落库。
"""
from __future__ import annotations

import asyncio
import json
import sys
import time

import asyncssh
import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import deps
from ..license_guard import require_engine_cap
from ..security import require_role

router = APIRouter(prefix="/api/hse/embed", tags=["hse-embed"])
CONFIG_KEY = "hs:hse:config"

# 部署状态（单任务，幂等重入由前端控制）
_state: dict = {"running": False, "target": "", "step": "", "error": ""}
# fire-and-forget 后台任务持引用（防 GC，RUF006）
_BG_TASKS: set[asyncio.Task] = set()


class SshIn(BaseModel):
    username: str = Field(min_length=1)
    password: str | None = None
    private_key: str | None = None


class DeployIn(BaseModel):
    target: str = "local"          # "local" 或节点 ID
    port: int = 11434
    model: str = "bge-m3"
    models_dir: str = ""           # 模型存放位置（空=Ollama 默认）
    ssh: SshIn | None = None       # target 为节点时必填（凭证不落库）


async def _event(r, level: str, msg: str) -> None:
    try:
        pipe = r.pipeline()
        pipe.rpush("hs:events", json.dumps(
            {"ts": time.time(), "level": level, "msg": msg}, ensure_ascii=False))
        pipe.ltrim("hs:events", -500, -1)
        await pipe.execute()
    except Exception:
        pass


async def _probe(url: str, model: str, timeout: float = 6.0) -> tuple[bool, str]:
    """健康检查：/api/tags 列出模型 + 试一次真实 embedding。"""
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as c:
            tags = (await c.get(f"{url}/api/tags")).json()
            names = [m.get("name", "") for m in tags.get("models", [])]
            if not any(n == model or n.startswith(f"{model}:") for n in names):
                return False, f"模型列表无 {model}（现有: {', '.join(names) or '空'}）"
            d = (await c.post(f"{url}/v1/embeddings",
                              json={"model": model, "input": "ping"})).json()
            if d.get("data", [{}])[0].get("embedding"):
                return True, "ok"
            return False, "embedding 返回异常"
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"


# ---------- Linux 节点（SSH） ----------
_LINUX_SCRIPT = r"""
set -e
PORT={port}; MODEL="{model}"; MDIR="{models_dir}"
echo "== 检查 ollama =="
if ! command -v ollama >/dev/null 2>&1; then
  echo "ollama 未安装，自动安装…"
  curl -fsSL https://ollama.com/install.sh | sudo -n sh || curl -fsSL https://ollama.com/install.sh | sh
fi
ollama --version
echo "== 配置启动（port=$PORT） =="
ENVV="OLLAMA_HOST=0.0.0.0:$PORT"
[ -n "$MDIR" ] && ENVV="$ENVV OLLAMA_MODELS=$MDIR"
if [ "$PORT" = "11434" ] && systemctl is-active ollama >/dev/null 2>&1; then
  echo "复用 systemd ollama 服务"
else
  pkill -f "ollama serve" 2>/dev/null || true
  sleep 1
  env $ENVV setsid nohup ollama serve > /tmp/ollama-hse.log 2>&1 < /dev/null &
  echo "已启动 ollama serve（$ENVV）"
fi
echo "== 等待端口就绪 =="
for i in $(seq 1 45); do
  curl -s -m 2 "http://127.0.0.1:$PORT/api/tags" >/dev/null 2>&1 && break
  sleep 1
done
curl -s -m 2 "http://127.0.0.1:$PORT/api/tags" >/dev/null || {{ echo "端口未就绪"; exit 1; }}
echo "== 拉取模型 $MODEL =="
OLLAMA_HOST="127.0.0.1:$PORT" ollama pull "$MODEL"
echo "== 完成 =="
"""


async def _deploy_node(r, node_id: str, req: DeployIn) -> str:
    conn_info = await r.hgetall(f"hs:conn:{node_id}")
    if not conn_info:
        raise RuntimeError(f"节点 {node_id} 无连接信息（先纳管）")
    if not req.ssh or (not req.ssh.password and not req.ssh.private_key):
        raise RuntimeError("部署到节点需提供本次 SSH 凭证（不落库）")
    host = conn_info["host"]
    kw: dict = {"host": host, "port": int(conn_info.get("port", 22)),
                "username": req.ssh.username, "known_hosts": None, "connect_timeout": 15}
    if req.ssh.private_key:
        kw["client_keys"] = [asyncssh.import_private_key(req.ssh.private_key)]
    else:
        kw["password"] = req.ssh.password
    script = _LINUX_SCRIPT.format(port=req.port, model=req.model,
                                  models_dir=req.models_dir)
    async with asyncssh.connect(**kw) as conn:
        await _event(r, "INFO", f"embed ▸ {node_id}({host}) 开始部署 ollama+{req.model}")
        proc = await conn.create_process("bash -s", input=script)
        async for line in proc.stdout:
            line = line.rstrip()
            if line:
                await _event(r, "INFO", f"embed ▸ {node_id}: {line[:120]}")
        await proc.wait()
        if proc.exit_status != 0:
            err = ""
            async for line in proc.stderr:
                err += line
            raise RuntimeError(f"远端部署失败(rc={proc.exit_status}): {err[-200:]}")
    return f"http://{host}:{req.port}"


# ---------- 本机 ----------
async def _local_run(cmd: str, timeout: float = 600.0) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_shell(
        cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except TimeoutError:
        proc.kill()
        return -1, f"超时({timeout}s)"
    return proc.returncode or 0, out.decode(errors="replace")


async def _tags_ok(url: str, timeout: float = 3.0) -> bool:
    """ollama 服务是否在响应（不看模型列表）。"""
    try:
        async with httpx.AsyncClient(timeout=timeout, trust_env=False) as c:
            return (await c.get(f"{url}/api/tags")).status_code == 200
    except Exception:
        return False


def _lan_ip() -> str:
    """宿主 LAN IP：console/HSE 容器经它回连宿主发布的端口。env 优先，REDIS_* 解析兜底。"""
    import os
    import re
    v = os.environ.get("LAN_IP", "")
    if v:
        return v
    m = re.search(r"redis://([^:/]+)",
                  os.environ.get("REDIS_ADVERTISE", "") or os.environ.get("REDIS_URL", ""))
    return m.group(1) if m else "127.0.0.1"


async def _deploy_local_docker(r, req: DeployIn) -> str:
    """容器化部署：ollama 作为宿主兄弟容器（console 挂载了 docker.sock）。

    要点：URL 用宿主 LAN IP（容器间经宿主发布端口互访）；模型经 HTTP API 拉取
    （流式进度进事件流），数据落 named volume hengshu-ollama 持久。
    """
    import os
    image = os.environ.get("OLLAMA_IMAGE", "docker.m.daocloud.io/ollama/ollama:latest")
    name = "hengshu-ollama"
    url_loop = f"http://127.0.0.1:{req.port}"
    url = f"http://{_lan_ip()}:{req.port}"
    # 已有 ollama 服务直接复用：先探环回（dev 宿主进程），再探 LAN IP（生产既有服务）
    if await _tags_ok(url_loop):
        await _event(r, "OK", f"embed ▸ 检测到 ollama 服务已在运行：{url_loop}（复用）")
        url = url_loop
    elif await _tags_ok(url):
        await _event(r, "OK", f"embed ▸ 检测到 ollama 服务已在运行：{url}（复用）")
    else:
        rc, out = await _local_run(f"docker inspect -f '{{{{.State.Running}}}}' {name}", 15)
        if rc == 0 and out.strip() == "true":
            await _event(r, "INFO", "embed ▸ ollama 容器在运行但服务未就绪，等待…")
        else:
            await _local_run(f"docker rm -f {name}", 15)
            # 显式 pull 带重试（镜像站偶发 EOF；docker run 不自重试）
            await _event(r, "INFO", f"embed ▸ 本机无 ollama，拉取镜像 {image}…")
            pulled = False
            for attempt in range(1, 4):
                rc, out = await _local_run(f"docker pull {image}", 1800)
                if rc == 0:
                    pulled = True
                    break
                await _event(r, "WARN", f"embed ▸ 镜像拉取第 {attempt} 次失败，重试…（{out[-100:]}）")
            if not pulled:
                raise RuntimeError(
                    f"ollama 镜像拉取失败（{out[-150:]}）——可设 OLLAMA_IMAGE=<可用镜像> 后重试")
            rc, out = await _local_run(
                f"docker run -d --name {name} --restart unless-stopped "
                f"-p {req.port}:11434 -v hengshu-ollama:/root/.ollama {image}", 60)
            if rc != 0:
                raise RuntimeError(f"ollama 容器启动失败：{out[-200:]}")
        for _ in range(60):
            if await _tags_ok(url):
                break
            await asyncio.sleep(2)
        if not await _tags_ok(url):
            raise RuntimeError("ollama 服务 120s 未就绪（docker logs hengshu-ollama 看原因）")
        await _event(r, "OK", f"embed ▸ ollama 容器就绪：{url}")
    # 拉模型（HTTP API 流式进度；数据落在容器 named volume）
    await _event(r, "INFO", f"embed ▸ 拉取模型 {req.model}（数 GB，需数分钟）…")
    async with httpx.AsyncClient(timeout=httpx.Timeout(7200.0, connect=30.0),
                                 trust_env=False) as c:
        async with c.stream("POST", f"{url}/api/pull",
                            json={"name": req.model, "stream": True}) as resp:
            if resp.status_code != 200:
                raise RuntimeError(f"ollama pull 失败：HTTP {resp.status_code}")
            last = -10
            async for line in resp.aiter_lines():
                if not line.strip():
                    continue
                try:
                    d = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if d.get("error"):
                    raise RuntimeError(f"ollama pull 失败：{str(d['error'])[:150]}")
                total, done = d.get("total") or 0, d.get("completed") or 0
                if total and done:
                    pct = int(done * 100 / total)
                    if pct >= last + 10:
                        last = pct
                        await _event(r, "INFO", f"embed ▸ {req.model} {pct}%")
    return url


async def _deploy_local_host(r, req: DeployIn, win: bool) -> str:
    """宿主进程直装（dev 机 / 无 docker.sock 场景兜底）。"""
    if win and req.port != 11434:
        raise RuntimeError("本机(Windows)部署仅支持默认端口 11434"
                           "（自定义端口请部署到集群节点）")
    rc, out = await _local_run("ollama --version" if not win else "where ollama")
    if rc != 0:
        await _event(r, "INFO", "embed ▸ 本机无 ollama，自动安装…")
        if win:
            rc, out = await _local_run(
                "winget install -e --id Ollama.Ollama --silent --accept-package-agreements "
                "--accept-source-agreements", timeout=600)
            if rc != 0:
                raise RuntimeError(f"winget 安装 ollama 失败：{out[-200:]}")
            await asyncio.sleep(8)  # 等托盘自启
        else:
            rc, out = await _local_run("curl -fsSL https://ollama.com/install.sh | sh", 600)
            if rc != 0:
                raise RuntimeError(f"安装 ollama 失败：{out[-200:]}")
            await _local_run("setsid nohup ollama serve > /tmp/ollama-hse.log 2>&1 &", 5)
            await asyncio.sleep(3)
    else:
        await _event(r, "OK", f"embed ▸ 本机 ollama 已就绪: {out.strip().splitlines()[-1][:80]}")
    url = f"http://127.0.0.1:{req.port}"
    for _ in range(30):
        if await _tags_ok(url, timeout=2):
            break
        await asyncio.sleep(1)
    await _event(r, "INFO", f"embed ▸ 拉取模型 {req.model}（数 GB，需数分钟）…")
    rc, out = await _local_run(f"ollama pull {req.model}", timeout=1800)
    if rc != 0:
        raise RuntimeError(f"ollama pull 失败：{out[-200:]}")
    return url


async def _deploy_local(r, req: DeployIn) -> str:
    win = sys.platform.startswith("win")
    # 容器优先：console 挂了宿主 docker.sock 就能以兄弟容器方式部署 ollama
    rc, _ = await _local_run("docker version --format '{{.Server.Version}}'", 20)
    if rc == 0:
        return await _deploy_local_docker(r, req)
    return await _deploy_local_host(r, req, win)


# ---------- API ----------
@router.get("/status", dependencies=[Depends(require_engine_cap("semantic"))])
async def status(r=Depends(deps.get)) -> dict:
    cfg = await r.hgetall(CONFIG_KEY)
    url = cfg.get("embedding_url", "")
    model = cfg.get("embedding_model", "bge-m3")
    ok, note = (False, "未配置")
    if url:
        ok, note = await _probe(url, model)
    return {"url": url, "model": model, "ok": ok, "note": note,
            "deploying": _state["running"], "step": _state["step"],
            "deploy_error": _state["error"]}


@router.post("/deploy", dependencies=[Depends(require_role("operator")), Depends(require_engine_cap("semantic"))])
async def deploy(req: DeployIn, r=Depends(deps.get)) -> dict:
    if _state["running"]:
        raise HTTPException(409, "已有部署任务进行中")
    _state.update(running=True, target=req.target, step="启动", error="")

    async def job() -> None:
        try:
            if req.target == "local":
                url = await _deploy_local(r, req)
            else:
                url = await _deploy_node(r, req.target, req)
            _state["step"] = "健康检查"
            ok, note = await _probe(url, req.model, timeout=30)
            if not ok:
                raise RuntimeError(f"部署后健康检查失败：{note}")
            await r.hset(CONFIG_KEY, mapping={
                "embedding_url": url, "embedding_model": req.model})
            _state["step"] = "完成"
            await _event(r, "OK", f"embed ▸ 语义引擎已接入：{url}（模型 {req.model}）")
        except Exception as e:
            _state["error"] = str(e)[:300]
            _state["step"] = "失败"
            await _event(r, "ERR", f"embed ▸ 部署失败：{str(e)[:200]}")
        finally:
            _state["running"] = False

    t = asyncio.create_task(job())
    _BG_TASKS.add(t)
    t.add_done_callback(_BG_TASKS.discard)
    return {"accepted": True, "target": req.target,
            "note": "部署在后台执行，进度见集群事件流 / GET status 轮询"}

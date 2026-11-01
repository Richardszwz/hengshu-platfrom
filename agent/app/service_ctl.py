"""服务启停（方案书 §3.8.1）：管理员自定义启动命令，双后端自动选择。

后端：
- docker：Agent 容器挂 /var/run/docker.sock，推理服务跑成容器
  （--gpus all、端口映射、env、自定义 image + start_cmd 为容器内命令）
- process：裸机降级，subprocess 进程组（开发机/mock 场景）

切换：AGENT_SERVICE_BACKEND=docker|process，默认按 /var/run/docker.sock 存在与否。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import signal

from fastapi import HTTPException
from pydantic import BaseModel, Field


class StartRequest(BaseModel):
    name: str
    image: str = "vllm/vllm-openai:latest"   # 推理容器镜像（管理员可改）
    start_cmd: str                            # 容器内启动命令（vllm serve ...）
    port: int
    workdir: str = "/workspace"
    env: dict[str, str] = Field(default_factory=dict)
    # 卷挂载：["宿主机路径:容器路径[:ro]"]，模型权重必须靠它进容器
    volumes: list[str] = Field(default_factory=list)
    # 档位别名（HSE 路由用）："" 不分档 | fast | medium | strong
    tier: str = ""
    # 服务类型：chat（OpenAI 对话，默认）| embedding | image（图像生成）| custom（自定义框架，只纳管不进路由池）
    kind: str = "chat"
    # 健康探测路径（自定义框架用）：空=按类型默认（vllm /health；custom /）
    health_path: str = ""
    # 共享内存大小（多卡 TP/大模型 NCCL 需要）：空=agent 默认 8g（env AGENT_SHM_SIZE 可调默认）
    shm_size: str = ""


def _backend() -> str:
    forced = os.getenv("AGENT_SERVICE_BACKEND", "")
    if forced in ("docker", "process"):
        return forced
    return "docker" if os.path.exists("/var/run/docker.sock") else "process"


# 进程模式句柄（裸机降级用）
_procs: dict[str, asyncio.subprocess.Process] = {}


async def _run(cmd: list[str], timeout: float = 30.0) -> tuple[int, str]:
    p = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(p.communicate(), timeout=timeout)
    except TimeoutError:
        p.kill()
        raise HTTPException(504, f"cmd timeout: {cmd[0]}") from None
    return p.returncode or 0, out.decode(errors="ignore")


def _docker_available() -> bool:
    return shutil.which("docker") is not None


# 拉镜像进度上报回调（main 注入，写节点系统日志）
progress_cb = None


async def start_docker(req: StartRequest) -> str:
    if not _docker_available():
        raise HTTPException(500, "docker CLI unavailable")
    name = f"hs-svc-{req.name}"
    if await is_running(req.name):
        return f"container {name} already running"
    # 镜像不在本地则先拉取（大镜像可达数十分钟：长超时 + 每分钟进度事件 + 超时自动续拉一次）
    rc, _ = await _run(["docker", "image", "inspect", req.image], timeout=15.0)
    if rc != 0:
        prc, pout = -1, ""
        for attempt in (1, 2):
            pull = asyncio.create_task(_run(["docker", "pull", req.image], timeout=3600.0))
            await asyncio.sleep(0)  # 让即时完成的任务先落地（测试/已缓存场景）
            waited = 0
            while not pull.done():
                await asyncio.sleep(60)
                waited += 1
                if progress_cb:
                    await progress_cb("INFO", f"svc ▸ {req.name} 镜像拉取中… 已 {waited} 分钟（{req.image}）")
            try:
                prc, pout = pull.result()
            except HTTPException as e:
                if e.status_code == 504 and attempt == 1:
                    if progress_cb:
                        await progress_cb("WARN", f"svc ▸ {req.name} 拉取超时，续拉第 2 次（已完成层不丢）")
                    continue
                raise
            break
        rc2, _ = await _run(["docker", "image", "inspect", req.image], timeout=15.0)
        if prc != 0 and rc2 != 0:
            raise HTTPException(502,
                f"镜像拉取失败且本地不存在: {req.image}。"
                f"网络不通时可换镜像站前缀（docker.1ms.run/ / hub.rat.dev/ 等），"
                f"或在目标机 docker load 离线镜像。pull 输出: {pout[-300:]}")
    env_flags: list[str] = []
    for k, v in req.env.items():
        env_flags += ["-e", f"{k}={v}"]
    vol_flags: list[str] = []
    for vol in req.volumes:
        # 仅接受 host:container[:opts] 形式，防注入
        parts = vol.split(":")
        if len(parts) in (2, 3) and parts[0].startswith("/") and parts[1].startswith("/"):
            vol_flags += ["-v", vol]
    import os as _os
    import re as _re
    # 共享内存：请求指定 > 节点 env 默认 > 8g（白名单格式防注入）
    shm = req.shm_size or _os.getenv("AGENT_SHM_SIZE", "8g")
    if not _re.fullmatch(r"\d+[mgMG]", shm):
        shm = "8g"
    rc, out = await _run([
        "docker", "run", "-d", "--name", name,
        "--restart", "unless-stopped",
        "--gpus", "all",
        "--shm-size", shm,
        "--ipc=host",           # 多卡 TP NCCL POSIX shm 段跨进程 attach 必需（vllm 官方多卡示例标配）
        "--entrypoint", "sh",   # 覆盖镜像 ENTRYPOINT（vllm-openai 等镜像自带 entrypoint 会把命令吞成参数）
        "-p", f"{req.port}:{req.port}",
        "-w", req.workdir,
        *env_flags, *vol_flags,
        req.image,
        "-c", req.start_cmd,
    ], timeout=300.0)   # 21GB+ 镜像首次创建（层解压/IO）120s 不够——X2 vllm 504 实录
    if rc != 0:
        raise HTTPException(500, f"docker run failed: {out[-400:]}")
    return f"container {name} started"


async def stop_docker(name: str) -> str:
    cname = f"hs-svc-{name}"
    rc, out = await _run(["docker", "rm", "-f", cname], timeout=60.0)
    if rc != 0 and "No such container" not in out:
        raise HTTPException(500, f"docker rm failed: {out[-300:]}")
    return f"container {cname} stopped"


async def logs_docker(name: str, tail: int) -> list[str]:
    cname = f"hs-svc-{name}"
    rc, out = await _run(["docker", "logs", "--tail", str(tail), cname], timeout=30.0)
    if rc != 0:
        return [f"[agent] {out.strip()[-200:]}" or f"[agent] container {cname} not found"]
    return out.splitlines()[-tail:]


async def start_process(req: StartRequest) -> str:
    p = await asyncio.create_subprocess_shell(
        req.start_cmd,
        cwd=req.workdir if os.path.isdir(req.workdir) else None,
        env={**os.environ, **req.env},
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
        preexec_fn=os.setsid if hasattr(os, "setsid") else None,
    )
    _procs[req.name] = p
    return f"pid {p.pid} started"


async def stop_process(name: str) -> str:
    p = _procs.pop(name, None)
    if p is None:
        return "not running"
    try:
        os.killpg(os.getpgid(p.pid), signal.SIGTERM)
    except Exception:
        p.terminate()
    return "stopped"


async def logs_process(name: str, tail: int) -> list[str]:
    return [f"[agent] process-mode logs: {name} (stdout 未捕获, P1.2 落盘采集)"]


class ServiceCtl:
    async def start(self, req: StartRequest) -> str:
        if _backend() == "docker":
            return await start_docker(req)
        return await start_process(req)

    async def stop(self, name: str) -> str:
        if _backend() == "docker":
            return await stop_docker(name)
        return await stop_process(name)

    async def logs(self, name: str, tail: int = 100) -> list[str]:
        if _backend() == "docker":
            return await logs_docker(name, tail)
        return await logs_process(name, tail)


async def discover_service_containers() -> list[dict]:
    """扫描运行中的 hs-svc-* 容器 → [{name, image, start_cmd, port}]。
    野容器自动纳管用：容器在跑但 agent INSTANCES 里没有（如登记被清/agent 换过），
    从容器配置恢复 spec 重新登记。非 docker 后端 → []。"""
    if _backend() != "docker":
        return []
    rc, out = await _run(["docker", "ps", "--filter", "name=^/hs-svc-",
                          "--format", "{{.Names}}"], timeout=20.0)
    if rc != 0 or not out.strip():
        return []
    found: list[dict] = []
    for cname in out.split():
        svc = cname.removeprefix("hs-svc-")
        if not svc:
            continue
        rc2, meta = await _run(
            ["docker", "inspect", "-f",
             "{{.Config.Image}}||{{json .Config.Cmd}}||{{json .HostConfig.PortBindings}}",
             cname], timeout=15.0)
        if rc2 != 0:
            continue
        parts = meta.strip().split("||")
        if len(parts) != 3:
            continue
        image, cmd_json, pb_json = parts
        start_cmd = ""
        try:
            import json as _json
            cmd = _json.loads(cmd_json) or []
            # docker run 形态：["sh","-c","<start_cmd>"]（start_docker 的 entrypoint 包裹）
            start_cmd = cmd[-1] if cmd else ""
        except Exception:
            pass
        port = 0
        try:
            import json as _json
            pb = _json.loads(pb_json) or {}
            for cport in pb:                       # "8100/tcp" → 8100
                port = int(cport.split("/")[0])
                break
        except Exception:
            pass
        if start_cmd and port:
            found.append({"name": svc, "image": image,
                          "start_cmd": start_cmd, "port": port})
    return found


async def is_running(name: str) -> bool:
    """实例真实运行状态（docker inspect / 进程表）。"""
    if _backend() == "docker":
        rc, out = await _run(["docker", "inspect", "-f", "{{.State.Running}}",
                              f"hs-svc-{name}"], timeout=15.0)
        return rc == 0 and out.strip() == "true"
    p = _procs.get(name)
    return p is not None and p.returncode is None


async def container_state(name: str) -> tuple[str, int]:
    """(docker State.Status, RestartCount)；崩溃循环 = restarting 或重启次数高。

    非 docker 后端/容器不存在 → ("", 0)。
    """
    if _backend() != "docker":
        return "", 0
    rc, out = await _run(
        ["docker", "inspect", "-f", "{{.State.Status}} {{.RestartCount}}",
         f"hs-svc-{name}"], timeout=15.0)
    if rc != 0 or not out.strip():
        return "", 0
    parts = out.split()
    try:
        return parts[0], int(parts[1])
    except (IndexError, ValueError):
        return parts[0] if parts else "", 0

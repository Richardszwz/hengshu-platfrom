"""模型自动分发：统一 /models 约定下的 ensure_model 编排。

规则：目标节点已有 → 直接用；没有 → 找有的节点内网 tar 流拷贝（经控制台中转，
两端无需互信）；都没有 → 目标节点在线拉取（modelscope，Agent 容器内执行）。

全程写 hs:events（集群事件流）+ hs:nodelog:{node}（节点系统日志）。
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

import asyncssh
import httpx

from .crypto import use_credential
from .keys import CRED_PREFIX, NODE_PREFIX

log = logging.getLogger("hengshu.model_dist")

EVENTS_KEY = "hs:events"


def models_root(conn: dict) -> str:
    """节点宿主机模型根目录：models_mount（如 /home/user/models:/models:ro）优先，
    缺省按 SSH 用户推导 /home/<user>/models。"""
    mount = conn.get("models_mount", "")
    if mount:
        return mount.split(":", 1)[0]
    user = conn.get("username", "root")
    return "/root/models" if user == "root" else f"/home/{user}/models"


async def _emit(r, level: str, msg: str, node: str | None = None) -> None:
    item = json.dumps({"ts": round(time.time(), 3), "level": level, "msg": msg},
                      ensure_ascii=False)
    pipe = r.pipeline()
    pipe.rpush(EVENTS_KEY, item)
    pipe.ltrim(EVENTS_KEY, -200, -1)
    if node:
        pipe.rpush(f"hs:nodelog:{node}", item)
        pipe.ltrim(f"hs:nodelog:{node}", -200, -1)
    await pipe.execute()


async def _agent_addr(r, nid: str) -> str:
    h = await r.hgetall(f"{NODE_PREFIX}{nid}")
    conn = await r.hgetall(f"hs:conn:{nid}")
    return (f"http://{conn['host']}:9100" if conn.get("host")
            else h.get("agent_addr", ""))


async def node_models(r, nid: str, *, complete_only: bool = True) -> list[str]:
    """节点现有模型目录名列表（Agent 一次性容器列宿主机目录）。

    complete_only=True（默认）：只认完整目录（含 config/params/权重文件）——
    半成品目录不得判"已有"（否则 vllm 起空目录崩溃循环，见 Qwen-Image 事故）。
    旧 agent（无 complete 字段）按名字透传，保持兼容。
    """
    addr = await _agent_addr(r, nid)
    conn = await r.hgetall(f"hs:conn:{nid}")
    if not addr:
        return []
    try:
        async with httpx.AsyncClient(timeout=70.0, trust_env=False) as c:
            d = (await c.post(f"{addr}/models/list",
                              json={"host_dir": models_root(conn)})).json()
            out = []
            for m in d.get("models", []):
                if complete_only and m.get("complete") is False:
                    continue
                out.append(m["name"])
            return out
    except Exception as e:
        log.warning("node_models %s failed: %s", nid, e)
        await _emit(r, "WARN", f"model ▸ {nid} 模型清单获取失败: {str(e)[:150]}", node=nid)
        return []


async def inventory(r) -> dict[str, list[str]]:
    """全在线节点模型清单（并行）。"""
    keys = await r.keys(f"{NODE_PREFIX}*")
    nids = []
    for k in keys:
        h = await r.hgetall(k)
        if int(h.get("last_seen", "0")) > time.time() - 15:
            nids.append(k.removeprefix(NODE_PREFIX))
    out = await asyncio.gather(*(node_models(r, n) for n in nids))
    return dict(zip(nids, out, strict=False))


async def _cred(r, nid: str) -> tuple[str, int, str, dict]:
    conn = await r.hgetall(f"hs:conn:{nid}")
    blob = await r.get(f"{CRED_PREFIX}{nid}")
    if not conn.get("host") or not blob:
        raise RuntimeError(f"节点 {nid} 无连接信息/凭证")
    secret = await use_credential(r, blob, nid, "模型跨机拷贝", who="system")
    kw: dict = {"known_hosts": None, "login_timeout": 15}
    if secret.startswith("-----BEGIN"):
        kw["client_keys"] = [asyncssh.import_private_key(secret)]
    else:
        kw["password"] = secret
    return conn["host"], int(conn.get("port", "22")), conn.get("username", "root"), kw


async def copy_image_between_nodes(r, src: str, dst: str, image: str) -> None:
    """镜像跨节点拷贝：src docker save → SSH 流 → dst docker load（与模型拷贝同通道）。
    用于目标机镜像站不通但集群内他机已有该镜像的场景（气隙/弱网刚需）。"""
    sh, sp, su, skw = await _cred(r, src)
    dh, dp, du, dkw = await _cred(r, dst)
    await _emit(r, "INFO", f"image ▸ {dst} 缺 {image}，从 {src} 内网拷贝开始（大镜像需数分钟）",
                node=dst)
    async with asyncssh.connect(sh, port=sp, username=su, **skw) as s, \
               asyncssh.connect(dh, port=dp, username=du, **dkw) as d:
        # docker 权限探测（X1 类机器用户不在 docker 组，需 sudo -n 回退，与安装器同逻辑）
        async def _docker_cmd(conn) -> str:
            rc = (await conn.run("docker version --format '{{.Server.Version}}'",
                                 check=False)).exit_status
            return "docker" if rc == 0 else "sudo -n docker"
        sdoc = await _docker_cmd(s)
        ddoc = await _docker_cmd(d)
        sp_ = await s.create_process(f"{sdoc} save {image}", encoding=None)
        dp_ = await d.create_process(f"{ddoc} load", encoding=None)
        total = 0
        last = time.time()
        try:
            while True:
                chunk = await sp_.stdout.read(1 << 20)
                if not chunk:
                    break
                dp_.stdin.write(chunk)
                await dp_.stdin.drain()
                total += len(chunk)
                if time.time() - last > 20:
                    await _emit(r, "INFO",
                                f"image ▸ {image} 拷贝中 {src}→{dst} 已 {total / 2**30:.1f} GiB",
                                node=dst)
                    last = time.time()
            dp_.stdin.write_eof()
        except (OSError, asyncssh.Error) as e:
            raise RuntimeError(f"镜像流传输中断 {src}→{dst}（已传 {total / 2**30:.1f} GiB）: "
                               f"{type(e).__name__} {e}") from e
        src_rc = (await sp_.wait(check=False)).exit_status
        dst_rc = (await dp_.wait(check=False)).exit_status
        if src_rc or dst_rc:
            serr = (await sp_.stderr.read())[-200:] if src_rc else ""
            derr = (await dp_.stderr.read())[-200:] if dst_rc else ""
            raise RuntimeError(f"镜像拷贝失败 src_rc={src_rc} dst_rc={dst_rc} "
                               f"src_err={serr} dst_err={derr}")
    await _emit(r, "OK", f"image ▸ {image} 拷贝完成 {src} → {dst}（{total / 2**30:.1f} GiB）",
                node=dst)


async def preflight_vram(r, node: str, model: str, start_cmd: str) -> str | None:
    """启动前显存预检：模型权重体积 vs 节点有效显存（TP 多卡合计）。
    返回 None=放行；返回字符串=拦截原因（调用方拒启）。
    数据缺失（旧 agent 无 vram_total_gb / 模型大小未知）一律放行——预检是护栏不是闸门。"""
    import re as _re
    h = await r.hgetall(f"hs:node:{node}")
    per_card = float(h.get("vram_total_gb") or 0)
    if per_card <= 0:
        return None
    tp = 1
    m = _re.search(r"--tensor-parallel-size[= ]+(\d+)", start_cmd or "")
    if m:
        tp = max(1, int(m.group(1)))
    budget = per_card * min(tp, int(h.get("gpu_count") or 1)) * 0.80
    # 模型权重体积：目标节点（已有则准）或任一在线节点的清单
    size_gb = 0.0
    for nid in {node, *(await inventory(r)).keys()}:
        try:
            addr = await _agent_addr(r, nid)
            conn = await r.hgetall(f"hs:conn:{nid}")
            if not addr or not conn:
                continue
            async with httpx.AsyncClient(timeout=30.0, trust_env=False) as c:
                d = (await c.post(f"{addr}/models/list",
                                  json={"host_dir": models_root(conn)})).json()
            for it in d.get("models", []):
                if it.get("name") == model and it.get("size_mb"):
                    size_gb = it["size_mb"] / 1024
                    break
            if size_gb:
                break
        except Exception as ex:
            log.debug("preflight size probe %s failed: %s", nid, ex)
            continue
    if size_gb <= 0:
        return None
    need = size_gb * 1.25     # 权重 + CUDA graph/激活等运行开销的经验系数
    if need > budget:
        return (f"显存预检拦截：{model} 权重 {size_gb:.1f} GiB ×1.25 开销系数 = {need:.1f} GiB，"
                f"超过 {node} 有效显存预算 {budget:.1f} GiB"
                f"（{int(h.get('gpu_count') or 1)} 卡 × {per_card:.0f} GB × TP{tp} × 0.8）。"
                f"建议：--tensor-parallel-size 多卡分摊 / 换更强量化版本 / 换大显存节点")
    return None


async def ensure_image(r, node: str, image: str) -> str:
    """确保 node 上有镜像：先问本机（agent /images/has），缺则找他机有该镜像的节点内网拷贝。
    返回 local / copy:<src>；找不到任何源抛异常（调用方回落 console 镜像库/在线拉）。"""
    addr = await _agent_addr(r, node)
    if not addr:
        raise RuntimeError(f"节点 {node} Agent 不可达")
    async with httpx.AsyncClient(timeout=20.0, trust_env=False) as c:
        if (await c.post(f"{addr}/images/has", json={"image": image})).json().get("present"):
            return "local"
        # 找在线他机谁有
        for ck in await r.keys("hs:conn:*"):
            nid = ck.removeprefix("hs:conn:")
            if nid == node or await r.get(f"hs:node_del:{nid}"):
                continue
            h = await r.hgetall(f"hs:node:{nid}")
            if not h or int(h.get("last_seen", "0")) < time.time() - 20:
                continue
            a2 = await _agent_addr(r, nid)
            if not a2:
                continue
            try:
                if (await c.post(f"{a2}/images/has", json={"image": image})).json().get("present"):
                    await copy_image_between_nodes(r, nid, node, image)
                    return f"copy:{nid}"
            except Exception as ex:
                log.warning("image copy from %s failed: %s", nid, ex)
                await _emit(r, "WARN",
                            f"image ▸ 从 {nid} 拷贝失败（试下一源）: {str(ex)[:150]}", node=node)
                continue
    raise RuntimeError(f"集群内无节点有镜像 {image}")


async def copy_between_nodes(r, src: str, dst: str, model: str) -> None:
    """内网 tar 流拷贝（经控制台中转）：src:models_root/model → dst:models_root/model。

    防护：
    - 目标根目录先做 mkdir 预检（rc 非零 → 描述性报错，不再空消息）
    - 先落到 <model>.hs-part 临时名，成功后 mv 成正式名 —— 拷贝中断不留半成品目录
      （否则 node_models 看见半截目录就跳过分发，vllm 起不来）
    """
    sh, sp, su, skw = await _cred(r, src)
    dh, dp, du, dkw = await _cred(r, dst)
    sdir = models_root(await r.hgetall(f"hs:conn:{src}"))
    ddir = models_root(await r.hgetall(f"hs:conn:{dst}"))

    async with asyncssh.connect(dh, port=dp, username=du, **dkw) as d0:
        chk = await d0.run(f"mkdir -p {ddir} && test -w {ddir}", check=False)
        if chk.exit_status != 0:
            raise RuntimeError(
                f"目标节点 {dst} 的模型根目录 {ddir} 不存在且 SSH 用户 {du} 无法创建/写入。"
                f"请在该机建目录并授权，或把节点 models_mount 改为 /home/{du}/models:/models:ro")

    part = f"{model}.hs-part"
    async with asyncssh.connect(sh, port=sp, username=su, **skw) as s, \
               asyncssh.connect(dh, port=dp, username=du, **dkw) as d:
        sp_ = await s.create_process(f"tar cf - -C {sdir} {model}", encoding=None)
        dp_ = await d.create_process(
            f"rm -rf {ddir}/{part} && mkdir -p {ddir}/{part} && "
            f"tar xf - -C {ddir}/{part} --strip-components=1 && "
            f"rm -rf {ddir}/{model}.hs-done && mv {ddir}/{part} {ddir}/{model}.hs-done && "
            f"rm -rf {ddir}/{model} && mv {ddir}/{model}.hs-done {ddir}/{model}",
            encoding=None)
        total = 0
        last = time.time()
        try:
            while True:
                chunk = await sp_.stdout.read(1 << 20)
                if not chunk:
                    break
                dp_.stdin.write(chunk)
                await dp_.stdin.drain()
                total += len(chunk)
                if time.time() - last > 20:
                    await _emit(r, "INFO",
                                f"model ▸ {model} 拷贝中 {src}→{dst} 已 {total / 2**30:.1f} GiB",
                                node=dst)
                    last = time.time()
            dp_.stdin.write_eof()
        except (OSError, asyncssh.Error) as e:
            raise RuntimeError(
                f"tar 流传输中断 {src}→{dst}（已传 {total / 2**30:.1f} GiB）: "
                f"{type(e).__name__} {e}") from e
        src_rc = (await sp_.wait(check=False)).exit_status
        dst_rc = (await dp_.wait(check=False)).exit_status
        if src_rc or dst_rc:
            # 失败清理临时名，不留半成品
            try:
                await d.run(f"rm -rf {ddir}/{part}", check=False)
            except Exception:
                pass
            raise RuntimeError(f"tar 流拷贝失败 src_rc={src_rc} dst_rc={dst_rc}"
                               f"（{dst} 上已清理临时目录 {part}）")


async def ensure_model(r, node: str, model: str, repo: str = "") -> str:
    """确保 node 上有 model；返回来源：local / copy:<src> / download。异常向上抛。"""
    have = [m for m in await node_models(r, node) if not m.endswith(".hs-part")]
    if model in have:
        return "local"
    # 目录存在但内容不完整（缺 config/权重）→ 明示后走拉取补齐
    all_dirs = [m for m in await node_models(r, node, complete_only=False)
                if not m.endswith(".hs-part")]
    if model in all_dirs:
        await _emit(r, "WARN",
                    f"model ▸ {node} 上 {model} 目录存在但不完整（缺 config.json/权重），"
                    f"重新拉取补齐", node=node)
    # 第 1 级：他机查找（内网直连最快）
    inv = {n: [m for m in ms if not m.endswith(".hs-part")]
           for n, ms in (await inventory(r)).items()}
    src = next((n for n, ms in inv.items() if n != node and model in ms), None)
    if src:
        await _emit(r, "INFO",
                    f"model ▸ {node} 缺 {model}，从 {src} 内网拷贝开始", node=node)
        await copy_between_nodes(r, src, node, model)
        await _emit(r, "OK", f"model ▸ {model} 拷贝完成 {src} → {node}", node=node)
        return f"copy:{src}"
    # 第 2 级：模型库（NFS/Samba 全局仓库）——启用才尝试，失败/无货回落在线拉
    from . import model_repo
    try:
        if await model_repo.repo_fetch(r, node, model):
            return "repo"
    except Exception as e:
        await _emit(r, "WARN", f"model ▸ 模型库拉取失败（回落在线拉取）: {e}", node=node)
    # 在线拉取前明示查找范围（防「X1 明明有」类困惑——路径/目录名不一致是常见根因）
    probed = []
    for n in inv:
        conn_n = await r.hgetall(f"hs:conn:{n}")
        probed.append(f"{n}:{models_root(conn_n)}")
    await _emit(r, "INFO",
                f"model ▸ 集群无 {model}（已查 {'; '.join(probed) or '无在线节点'}）——"
                f"若模型在他机其他路径，请在该节点设置 models_mount 指向它", node=node)
    # 在线拉取
    repo = repo or (model if "/" in model else f"Qwen/{model}")
    addr = await _agent_addr(r, node)
    conn = await r.hgetall(f"hs:conn:{node}")
    if not addr:
        raise RuntimeError(f"节点 {node} Agent 不可达，无法在线拉取")
    await _emit(r, "INFO",
                f"model ▸ 集群无 {model}，{node} 在线拉取 {repo}（大模型需数十分钟）",
                node=node)
    async with httpx.AsyncClient(timeout=30.0, trust_env=False) as c:
        resp = await c.post(f"{addr}/models/download",
                            json={"repo": repo, "host_dir": models_root(conn),
                                  "name": model})
        if resp.status_code != 200:
            raise RuntimeError(f"在线拉取受理失败: {resp.text[:200]}")
    # 受理≠完成：轮询直到模型完整（config/权重齐）才许启动——否则容器起来必崩
    # （S3 实测：受理即下发启动 → 下载到一半容器崩溃循环）
    import asyncio as _aio
    deadline = time.time() + 90 * 60          # 大模型 90 分钟封顶
    while time.time() < deadline:
        await _aio.sleep(20)
        have = [m for m in await node_models(r, node) if not m.endswith(".hs-part")]
        if model in have:
            await _emit(r, "OK", f"model ▸ {node} 在线拉取完成且校验完整 → 下发启动", node=node)
            return "download"
    raise RuntimeError(f"{node} 在线拉取 {model} 90 分钟未完成——看节点系统日志确认下载状态")

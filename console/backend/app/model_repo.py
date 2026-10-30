"""全局模型仓库：NFS/Samba 网络共享作为模型第一来源。

优先级链（ensure_model）：全局仓库 → 他机拷贝 → 在线拉取。
挂载/检查/拷贝全部走 SSH（复用节点已有凭证，sudo -n 兜底）；Samba 密码加密落库（T5 crypto）。
纪律：仓库不可用（挂载失败/无此模型）静默回落下一级，不阻塞启动链路。
"""
from __future__ import annotations

import json
import re

import asyncssh

from .crypto import encrypt, use_credential
from .model_dist import _cred, _emit, models_root

REPO_KEY = "hs:settings:model_repo"

_SAFE = re.compile(r"^[\w.:/@\-]+$")          # 地址/挂载点白名单字符（防命令注入）


async def get_repo(r) -> dict:
    raw = await r.get(REPO_KEY)
    if not raw:
        return {"enabled": False}
    cfg = json.loads(raw)
    cfg.pop("password_enc", None)              # 密文不出 API
    cfg["password_set"] = bool(json.loads(raw).get("password_enc"))
    return cfg


async def get_repo_full(r) -> dict:
    """内部用（含解密密码）。"""
    raw = await r.get(REPO_KEY)
    if not raw:
        return {"enabled": False}
    cfg = json.loads(raw)
    if cfg.get("password_enc"):
        cfg["password"] = await use_credential(r, cfg["password_enc"], "_model_repo",
                                               "模型仓库访问", who="system")
    return cfg


async def set_repo(r, cfg: dict) -> dict:
    url = (cfg.get("url") or "").strip()
    mount = (cfg.get("mount_point") or "/mnt/hengshu-models").strip()
    if cfg.get("enabled"):
        if not url or not _SAFE.match(url):
            raise ValueError("仓库地址为空或含非法字符")
        if not _SAFE.match(mount):
            raise ValueError("挂载点含非法字符")
        if cfg.get("type") not in ("nfs", "samba"):
            raise ValueError("类型须为 nfs/samba")
    cur_raw = await r.get(REPO_KEY)
    cur = json.loads(cur_raw) if cur_raw else {}
    out = {"enabled": bool(cfg.get("enabled")), "type": cfg.get("type", "nfs"),
           "url": url, "mount_point": mount, "username": cfg.get("username", "")}
    # 密码：传了新的就加密更新；没传保留旧的
    if cfg.get("password"):
        out["password_enc"] = encrypt(cfg["password"])
    elif cur.get("password_enc"):
        out["password_enc"] = cur["password_enc"]
    await r.set(REPO_KEY, json.dumps(out, ensure_ascii=False))
    return await get_repo(r)


def _mount_cmd(cfg: dict) -> str:
    if cfg["type"] == "nfs":
        return f"mount -t nfs {cfg['url']} {cfg['mount_point']}"
    # samba
    auth = f"username={cfg['username']},password={cfg.get('password', '')}" \
        if cfg.get("username") else "guest"
    return f"mount -t cifs {cfg['url']} {cfg['mount_point']} -o {auth},iocharset=utf8"


async def _ssh_run(s, cmd: str) -> tuple[int, str]:
    res = await s.run(cmd, check=False)
    return int(res.exit_status), (res.stdout or "") + (res.stderr or "")


async def ensure_mounted(s, cfg: dict) -> None:
    """幂等挂载：已挂载跳过；未挂载则建目录+挂载（sudo -n 兜底）。"""
    mp = cfg["mount_point"]
    rc, _ = await _ssh_run(s, f"mountpoint -q {mp}")
    if rc == 0:
        return
    cmd = f"mkdir -p {mp} && {_mount_cmd(cfg)}"
    rc, out = await _ssh_run(s, cmd)
    if rc != 0:
        rc, out = await _ssh_run(s, f"sudo -n sh -c '{cmd}'")
    if rc != 0:
        raise RuntimeError(f"模型仓库挂载失败（{cfg['type']} {cfg['url']} → {mp}）: {out[:200]}")


def _complete_check_cmd(repo_model_path: str) -> str:
    """模型目录完整性：config.json 必备 + 任一权重文件（safetensors/bin/gguf）。"""
    return (f"test -f '{repo_model_path}/config.json' && "
            f"ls '{repo_model_path}'/*.safetensors '{repo_model_path}'/*.bin "
            f"'{repo_model_path}'/*.gguf 2>/dev/null | head -1 | grep -q .")


async def repo_fetch(r, node: str, model: str) -> bool:
    """从全局仓库拉模型到节点本地。仓库无此模型/不完整 → 返回 False（调用方回落下一级）。
    拷贝落 .hs-part 临时名后 mv 成正式名（与跨机拷贝同纪律，中断不留半成品）。"""
    cfg = await get_repo_full(r)
    if not cfg.get("enabled"):
        return False
    sh, sp, su, skw = await _cred(r, node)
    ddir = models_root(await r.hgetall(f"hs:conn:{node}"))
    src_path = f"{cfg['mount_point']}/{model}"
    if not _SAFE.match(model):
        raise RuntimeError(f"模型名含非法字符: {model}")
    async with asyncssh.connect(sh, port=sp, username=su, **skw) as s:
        await ensure_mounted(s, cfg)
        rc, _ = await _ssh_run(s, _complete_check_cmd(src_path))
        if rc != 0:
            return False                       # 仓库里没有/不完整 → 回落
        part = f"{model}.hs-part"
        await _emit(r, "INFO",
                    f"model ▸ {node} 从全局仓库拉取 {model}（{cfg['url']}）", node=node)
        cmd = (f"rm -rf {ddir}/{part} && cp -a {src_path} {ddir}/{part} && "
               f"mv {ddir}/{part} {ddir}/{model}")
        rc, out = await _ssh_run(s, cmd)
        if rc != 0:
            rc, out = await _ssh_run(s, f"sudo -n sh -c '{cmd}'")
        if rc != 0:
            await _ssh_run(s, f"rm -rf {ddir}/{part}")
            raise RuntimeError(f"从仓库拷贝失败: {out[:200]}")
    await _emit(r, "OK", f"model ▸ {model} 已从全局仓库就位 → {node}", node=node)
    return True

"""崩溃日志 → 人话诊断（纯函数，无依赖，供 main 与测试直接 import）。"""
from __future__ import annotations

import re

CRASH_PATTERNS = [
    ("Insufficient space in /dev/shm", "共享内存不足：多卡 TP/大模型需要大 /dev/shm——平台已默认 --shm-size 8g（AGENT_SHM_SIZE 可调）"),
    ("CUDA out of memory", "显存不足（OOM）：权重+KV 超出卡的容量——降 max-model-len / 换量化版 / 多卡 TP"),
    ("KV cache is needed", "KV cache 缺口：上下文长度超显存预算——降 --max-model-len"),
    ("no kernel image is available", "GPU 架构不被支持（sm 版本太新/太旧）——换适配的推理镜像"),
    ("address already in use", "端口被占用——换端口或停掉占用进程"),
    ("No such file or directory", "模型路径不存在或挂载不对——检查卷挂载与模型目录名"),
    ("NCCL error", "NCCL 通信失败——消费卡（无 NVLink）多卡 TP 常需 env 加 NCCL_P2P_DISABLE=1（走共享内存回落）；仍失败则 NCCL_DEBUG=INFO 拿详细原因"),
    ("NCCL", "NCCL 通信错误——多卡/多机场景查网卡与驱动"),
    ("engine core initialization failed", None),   # 兜底模式不直接出诊断，等更具体的命中
]


def diagnose(lines: list[str]) -> str:
    """崩溃日志提炼人话诊断（匹配首个已知模式，尾部 40 行）。无匹配返回空串。"""
    tail = "\n".join(lines[-40:])
    for pat, diag in CRASH_PATTERNS:
        if pat.lower() in tail.lower():
            if diag is None:
                continue
            extra = ""
            m = re.search(r"estimated maximum model length is (\d+)", tail)
            if m:
                extra = f"（vllm 建议上限 {m.group(1)}）"
            return f"诊断：{diag}{extra}"
    # NCCL 深挖：unhandled system error 时解析传输层信号给精确建议（检测+建议，不硬改 env）
    full = "\n".join(lines)                 # P2P/SHM 信号在日志中段，深挖看全量
    if "nccl error" in full.lower() or "nccl" in full.lower():
        p2p_dead = "isAllDirectP2p 0" in full or "isAllCudaP2p 0" in full
        shm_dead = "ncclOsShmOpen" in full and "failed" in full.lower()
        if p2p_dead and shm_dead:
            return ("诊断：NCCL 的 P2P 与 SHM 传输都不可用（消费卡无 NVLink + 容器 SHM 段异常）——"
                    "建议该服务环境变量加：NCCL_P2P_DISABLE=1、NCCL_SHM_DISABLE=1、NCCL_SOCKET_IFNAME=lo"
                    "（强制走 TCP 回环，性能略降但可跑；支持 P2P 的机型不要加）")
        if shm_dead:
            return ("诊断：NCCL 共享内存传输失败（容器 SHM 段 attach 异常）——"
                    "建议环境变量加 NCCL_SHM_DISABLE=1 试 TCP 回环；或确认容器带 --ipc=host")
        if p2p_dead:
            return ("诊断：NCCL P2P 直传不可用（该机型无 NVLink/PCIe P2P 未开）——"
                    "建议环境变量加 NCCL_P2P_DISABLE=1（走共享内存）")
    return ""

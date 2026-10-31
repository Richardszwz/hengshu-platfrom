"""崩溃诊断提炼器（agent/app/diagnose.py）。"""
from app.diagnose import diagnose


def test_oom():
    out = diagnose(["torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 160 MiB"])
    assert "显存不足" in out and "TP" in out


def test_kv_gap_with_estimate():
    out = diagnose(["ValueError: 5.62 GiB KV cache is needed ... estimated maximum model length is 38416."])
    assert "max-model-len" in out and "38416" in out


def test_arch():
    out = diagnose(["CUDA error: no kernel image is available for execution on the device"])
    assert "架构" in out


def test_port_conflict():
    assert "端口" in diagnose(["OSError: address already in use"])


def test_fallback_pattern_alone_no_diag():
    # 只有兜底模式命中（无更具体信号）→ 不诊断
    assert diagnose(["RuntimeError: Engine core initialization failed."]) == ""


def test_no_match():
    assert diagnose(["everything looks fine"]) == ""


def test_nccl_p2p_and_shm_dead_suggestion():
    lines = ["NCCL INFO Check P2P Type isAllDirectP2p 0 directMode 0 isAllCudaP2p 0",
             "NCCL WARN Error while attaching to shared memory segment /dev/shm/nccl-x failed",
             "RuntimeError: NCCL error: unhandled system error"]
    out = diagnose(lines)
    assert "NCCL_P2P_DISABLE" in out and "NCCL_SHM_DISABLE" in out


def test_nccl_p2p_only_dead():
    lines = ["isAllDirectP2p 0", "RuntimeError: NCCL error: unhandled system error"]
    out = diagnose(lines)
    assert "NCCL_P2P_DISABLE" in out and "SHM_DISABLE" not in out

"""衡枢 Router 配置。"""
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    redis_url: str = "redis://localhost:6379/0"
    data_dir: str = ".data"                   # 本地暂存（桥接图片等）
    router_host: str = "0.0.0.0"
    router_port: int = 9000
    router_api_key: str = "demo-api-key"

    # 实例心跳 TTL（秒）：超过即视为失联，路由绕开
    instance_ttl: int = 15
    # 会话绑定滑动过期（秒）
    session_ttl: int = 24 * 3600
    # 会话历史消息上限（重放用）
    session_history_cap: int = 200
    # 代理到实例的超时
    upstream_timeout: float = 1800.0  # 慢后端（GB10 跑 27B 推理模型 ~9tok/s，长思维链需 6 分钟+）
    # 粘性系数（方案书：粘性 ×0.7，负载域下乘性降低 → 显著偏好原实例）
    sticky_factor: float = 0.7
    # 单次请求失败后重试的候选数（不含首选用例）
    max_retry: int = 1
    # HSE 路由引擎地址；空串=不启用（引擎失联自动降级默认池）
    hse_url: str = "http://127.0.0.1:9100"
    # HSE 决策超时（秒）：STD 信号µs级，超时即降级
    hse_timeout: float = 8.0  # 语义评估冷启动（Ollama 首调加载 bge-m3 数秒）不能拖死路由

    # 调度器模式：v1（默认，线性加权现状）/ v2（排队+KV+窗口TTFT 主信号）/ shadow（v1 生效，v2 同步计算落 hs:shadow:log）
    scheduler_mode: str = "v1"
    # v2 权重（env SCHED_V2_W_WAITING 等可覆盖；三者不强制归一，打分只做相对比较）
    sched_v2_w_waiting: float = 0.45
    sched_v2_w_kv: float = 0.30
    sched_v2_w_ttft: float = 0.25
    # v2 准入阈值（%）：超过即视为满员，分数 ×0.01 排尾（不再作为主排序信号，只做容量闸门）
    sched_v2_vram_gate: float = 98.0
    sched_v2_kv_gate: float = 99.0
    # shadow 决策记录环长度
    shadow_log_cap: int = 500

    # Redis 降级（T3）：鉴权 LRU 兜底 TTL（秒）；计量 WAL 文件与补写间隔
    auth_cache_ttl: float = 300.0
    usage_wal_path: str = ""                    # 空 = {data_dir}/usage-wal.jsonl
    wal_replay_interval: float = 10.0


settings = Settings()

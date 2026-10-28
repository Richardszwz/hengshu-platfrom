"""vllm 指标差分：counter→速率/窗口平均 TTFT。"""
import asyncio

from app.collectors import vllm as V

METRICS_1 = '''vllm:num_requests_running{engine="0",model_name="m"} 1.0
vllm:num_requests_waiting{engine="0",model_name="m"} 0.0
vllm:generation_tokens_total{engine="0",model_name="m"} 1000.0
vllm:time_to_first_token_seconds_sum{engine="0",model_name="m"} 1.0
vllm:time_to_first_token_seconds_count{engine="0",model_name="m"} 10.0
'''
METRICS_2 = '''vllm:num_requests_running{engine="0",model_name="m"} 2.0
vllm:num_requests_waiting{engine="0",model_name="m"} 3.0
vllm:generation_tokens_total{engine="0",model_name="m"} 1300.0
vllm:time_to_first_token_seconds_sum{engine="0",model_name="m"} 1.5
vllm:time_to_first_token_seconds_count{engine="0",model_name="m"} 15.0
'''


class _Resp:
    def __init__(self, text):
        self.text = text
        self.status_code = 200


class _Client:
    def __init__(self, text):
        self._text = text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def get(self, url):
        return _Resp(self._text)


def test_counter_delta_to_rate(monkeypatch):
    # 不打 time：asyncio 内部也调 monotonic。TTFT 与 dt 无关可精确断言，TPS 断 >0。
    monkeypatch.setattr(V.httpx, "AsyncClient", lambda timeout: _Client(METRICS_1))
    c = V.VllmCollector()
    s1 = asyncio.run(c.collect("http://x:8000"))
    assert s1.tokens_per_s == 0.0            # TPS 首样本无前值=0
    assert s1.ttft == 100.0                  # TTFT 累计平均首样本即有值 1.0s/10=100ms

    monkeypatch.setattr(V.httpx, "AsyncClient", lambda timeout: _Client(METRICS_2))
    s2 = asyncio.run(c.collect("http://x:8000"))
    assert s2.tokens_per_s > 0                # 300 tok 增量 / 实测 dt
    assert s2.ttft == 100.0                   # 累计平均 1.5s/15 = 100ms
    assert s2.sessions == 2 and s2.queue == 3.0
    V._PREV.clear()


METRICS_3 = '''vllm:num_requests_running{engine="0",model_name="m"} 1.0
vllm:num_requests_waiting{engine="0",model_name="m"} 0.0
vllm:generation_tokens_total{engine="0",model_name="m"} 1000.0
vllm:time_to_first_token_seconds_sum{engine="0",model_name="m"} 1.0
vllm:time_to_first_token_seconds_count{engine="0",model_name="m"} 10.0
vllm:gpu_cache_usage_perc{engine="0",model_name="m"} 0.30
'''
# 窗口 2：新增 5 个请求共 2.0s（窗口 TTFT 400ms，比累计慢）+ KV 涨到 85%
METRICS_4 = '''vllm:num_requests_running{engine="0",model_name="m"} 2.0
vllm:num_requests_waiting{engine="0",model_name="m"} 4.0
vllm:generation_tokens_total{engine="0",model_name="m"} 1500.0
vllm:time_to_first_token_seconds_sum{engine="0",model_name="m"} 3.0
vllm:time_to_first_token_seconds_count{engine="0",model_name="m"} 15.0
vllm:gpu_cache_usage_perc{engine="0",model_name="m"} 0.85
'''


def test_kv_and_window_ttft(monkeypatch):
    """v2 新信号：KV cache 占用率采集（0-1→%）+ 滑动窗口 TTFT 差分。"""
    monkeypatch.setattr(V.httpx, "AsyncClient", lambda timeout: _Client(METRICS_3))
    c = V.VllmCollector()
    s1 = asyncio.run(c.collect("http://y:8000"))
    assert s1.kv == 30.0                      # 0.30 → 30%
    assert s1.ttft_win == 100.0               # 首样本无差分 → 回落累计值

    monkeypatch.setattr(V.httpx, "AsyncClient", lambda timeout: _Client(METRICS_4))
    s2 = asyncio.run(c.collect("http://y:8000"))
    assert s2.kv == 85.0
    assert s2.ttft == 200.0                   # 累计 3.0/15=200ms（口径不变）
    assert s2.ttft_win == 400.0               # 窗口差分 (3.0-1.0)/(15-10)=400ms
    V._PREV.clear()


def test_kv_missing_gauge(monkeypatch):
    """老版本 vLLM 无 gpu_cache_usage_perc → kv=0，不炸。"""
    monkeypatch.setattr(V.httpx, "AsyncClient", lambda timeout: _Client(METRICS_1))
    c = V.VllmCollector()
    s = asyncio.run(c.collect("http://z:8000"))
    assert s.kv == 0.0
    V._PREV.clear()


def test_kv_new_metric_name(monkeypatch):
    """vllm 新版改名 kv_cache_usage_perc（无 gpu_ 前缀行）→ fallback 采集。"""
    text = METRICS_1 + 'vllm:kv_cache_usage_perc{engine="0",model_name="m"} 0.42\n'
    monkeypatch.setattr(V.httpx, "AsyncClient", lambda timeout: _Client(text))
    c = V.VllmCollector()
    s = asyncio.run(c.collect("http://w:8000"))
    assert s.kv == 42.0
    V._PREV.clear()

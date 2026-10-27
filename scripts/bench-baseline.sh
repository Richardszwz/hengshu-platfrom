#!/usr/bin/env bash
# T0 可复现基线：对照组（4×vLLM + nginx 轮询）编排 + 双侧压测执行。
# 压测一律用 vLLM 自带 vllm bench serve（不自写压测工具）。
#
# 用法（在推理机上执行，需 docker + python3 + pyyaml）：
#   scripts/bench-baseline.sh control-up   [--config bench/config.yaml] [--model-path /models/Qwen3-8B]
#   scripts/bench-baseline.sh run-control  --hengshu-url http://127.0.0.1:9000
#   scripts/bench-baseline.sh run-hengshu  --hengshu-url http://127.0.0.1:9000
#   scripts/bench-baseline.sh report       # 最新两份结果出对照数字
#   scripts/bench-baseline.sh control-down
set -euo pipefail
cd "$(dirname "$0")/.."

CONFIG="bench/config.yaml"
MODEL_PATH=""                 # 本地模型路径（空=用 config 的 HF 名，容器内下载）
HENGSHU_URL="http://127.0.0.1:9000"
CMD="${1:-}"; shift || true
while [ $# -gt 0 ]; do
  case "$1" in
    --config) CONFIG="$2"; shift 2;;
    --model-path) MODEL_PATH="$2"; shift 2;;
    --hengshu-url) HENGSHU_URL="$2"; shift 2;;
    *) echo "未知参数 $1" >&2; exit 2;;
  esac
done

# 从 config.yaml 提取参数（pyyaml 解析，导出 shell 变量）
eval "$(python3 - "$CONFIG" <<'PY'
import sys, yaml
c = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
m, l, ctl = c["meta"], c["load"], c["control"]
print(f"VLLM_IMAGE='{m['vllm_image']}'")
print(f"MODEL='{m['model']}'")
print(f"SERVED='{m['model_served_name']}'")
print(f"N_INST={ctl['instances']}")
print(f"GPU_UTIL={ctl['gpu_mem_util']}")
print(f"NGINX_PORT={ctl['nginx_listen']}")
print(f"EAGER={'--enforce-eager' if ctl.get('enforce_eager') else ''}")
print(f"LEVELS='{' '.join(map(str, l['concurrency_levels']))}'")
print(f"NPROMPTS={l['num_prompts_per_level']}")
print(f"IN_LEN={l['input_len']}")
print(f"OUT_LEN={l['output_len']}")
print(f"SEED={l['seed']}")
PY
)"

RT="bench/.runtime"
RESULTS="bench/results"
DATE="$(date +%F)"
mkdir -p "$RT" "$RESULTS"

compose_gen() {
  # 生成对照组 compose：N×vLLM + nginx 轮询
  {
    echo "services:"
    for i in $(seq 0 $((N_INST - 1))); do
      port=$((18100 + i))
      echo "  vllm$i:
    image: $VLLM_IMAGE
    command: --model '$MODEL' --served-model-name '$SERVED' --port $port
      --gpu-memory-utilization $GPU_UTIL $EAGER --max-model-len 4096
    ports: [\"$port:$port\"]
    ipc: host
    deploy: {resources: {reservations: {devices: [{driver: nvidia, capabilities: [gpu]}]}}}
    restart: unless-stopped"
    done
    echo "  bench-nginx:
    image: nginx:1.25
    ports: [\"$NGINX_PORT:80\"]
    volumes: [\"$PWD/$RT/nginx.conf:/etc/nginx/conf.d/default.conf:ro\"]
    depends_on: [$(seq 0 $((N_INST - 1)) | sed 's/^/vllm/' | paste -sd, -)]
    restart: unless-stopped"
  } > "$RT/docker-compose.yml"

  {
    echo "upstream bench_backend {"
    for i in $(seq 0 $((N_INST - 1))); do
      echo "    server host.docker.internal:$((18100 + i));"
    done
    echo "}
server {
    listen 80;
    location / { proxy_pass http://bench_backend; proxy_read_timeout 1800s; }
}"
  } > "$RT/nginx.conf"
}

bench_run() {  # $1=目标名(control/hengshu) $2=base_url
  local target="$1" url="$2"
  for c in $LEVELS; do
    local raw="$RT/raw-$target-c$c.json"
    echo "== $target 并发 $c（$NPROMPTS 请求）=="
    docker run --rm --network host -v "$PWD/$RT:/rt" \
      --entrypoint vllm "$VLLM_IMAGE" bench serve \
      --backend vllm --base-url "$url" --model "$SERVED" \
      --dataset-name random --random-input-len "$IN_LEN" --random-output-len "$OUT_LEN" \
      --num-prompts "$NPROMPTS" --max-concurrency "$c" \
      --temperature 0.0 --seed "$SEED" --ignore-eos \
      --stream --percentile-metrics ttft \
      --save-result --result-filename "/rt/$(basename "$raw")"
    python3 scripts/bench-normalize.py normalize \
      --raw "$raw" --config "$CONFIG" --target "$target" --concurrency "$c" \
      --out "$RESULTS/$DATE-$target-c$c.json"
  done
}

case "$CMD" in
  control-up)
    compose_gen
    docker compose -f "$RT/docker-compose.yml" up -d
    echo "对照组拉起中；等全部 /health 就绪："
    for i in $(seq 0 $((N_INST - 1))); do
      echo -n "  vllm$i :$((18100 + i)) "
      until curl -sf -m 3 "http://127.0.0.1:$((18100 + i))/health" >/dev/null 2>&1; do sleep 10; echo -n "."; done
      echo "OK"
    done
    curl -sf -m 5 "http://127.0.0.1:$NGINX_PORT/v1/models" >/dev/null && echo "nginx :$NGINX_PORT OK"
    ;;
  run-control)  bench_run control "http://127.0.0.1:$NGINX_PORT" ;;
  run-hengshu)  bench_run hengshu "$HENGSHU_URL" ;;
  report)
    latest_c=$(ls -t "$RESULTS"/*-control-c32.json 2>/dev/null | head -1 || true)
    latest_h=$(ls -t "$RESULTS"/*-hengshu-c32.json 2>/dev/null | head -1 || true)
    [ -n "$latest_c" ] && [ -n "$latest_h" ] || { echo "缺 c32 档位结果（先跑 run-control/run-hengshu）" >&2; exit 1; }
    python3 scripts/bench-normalize.py report "$latest_c" "$latest_h"
    ;;
  control-down) docker compose -f "$RT/docker-compose.yml" down ;;
  *) echo "用法: $0 control-up|run-control|run-hengshu|report|control-down [--config ...] [--model-path ...] [--hengshu-url ...]" >&2; exit 2;;
esac

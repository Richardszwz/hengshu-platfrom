#!/usr/bin/env bash
# 一键构建全组件双架构气隙交付 tar：agent / router / console / hse
# 用法: bash scripts/build-all-tars.sh   （单个组件可用 --only agent|router|console|hse）
# 产物: dist/<组件>-<x86_64|aarch64>.tar
set -euo pipefail
cd "$(dirname "$0")/.."
mkdir -p dist

ONLY=""
[ "${1:-}" = "--only" ] && ONLY="${2:-}"

# console 镜像需要 docker CLI 静态二进制（语义引擎 ollama 兄弟容器用）——缺则自动拉
# 源：aliyun docker-ce 静态包（直连最稳）；arm64 也可用 ubuntu pool 的 deb
fetch_docker_cli() {
  local tag="$1" arch="$2"   # tag=amd64|arm64  arch=x86_64|aarch64
  local dst="console/bin/docker-$tag"
  [ -s "$dst" ] && return 0
  echo "==> 预置 docker CLI（$tag）"
  mkdir -p console/bin
  local tmp; tmp=$(mktemp -d)
  curl -fSL --retry 3 --max-time 600 -o "$tmp/cli.tgz" \
    "https://mirrors.aliyun.com/docker-ce/linux/static/stable/$arch/docker-27.5.1.tgz"
  tar -xzf "$tmp/cli.tgz" -C "$tmp" docker/docker
  mv "$tmp/docker/docker" "$dst"
  chmod +x "$dst"
  rm -rf "$tmp"
}
fetch_docker_cli amd64 x86_64
fetch_docker_cli arm64 aarch64

# 组件:构建上下文（hse/console 需要仓库根带 libs/（hslicense 授权库）；image-server 带 extras/；其余 context=自身目录）
declare -A CTX=( [agent]=agent [router]=router [console]=. [hse]=. [image-server]=. )
declare -A DFILE=( [agent]=agent/Dockerfile [router]=router/Dockerfile [console]=console/Dockerfile [hse]=hse/Dockerfile [image-server]=extras/image_server/Dockerfile )

for comp in agent router console hse image-server; do
  [ -n "$ONLY" ] && [ "$comp" != "$ONLY" ] && continue
  for arch in amd64 arm64; do
    suffix=$arch; [ "$arch" = amd64 ] && suffix=x86_64; [ "$arch" = arm64 ] && suffix=aarch64
    echo "==> $comp linux/$arch → dist/$comp-$suffix.tar"
    # 基础镜像按组件分开传——全局 BASE_IMAGE 盲传给所有组件会把 agent 打到 pytorch 上（4.3GB 事故实录）：
    # - image-server arm64：NGC pytorch（Blackwell/Jetson 需 CUDA 12.8+）
    # - image-server amd64：可用 BASE_IMAGE 环境变量换镜像源（docker.io 不通时 daocloud）
    # - agent/router/console/hse：Dockerfile 自带默认基础镜像，不传 BASE_IMAGE
    EXTRA_ARGS=""
    if [ "$comp" = image-server ]; then
      if [ "$arch" = arm64 ]; then
        EXTRA_ARGS="--build-arg BASE_IMAGE=nvcr.io/nvidia/pytorch:25.09-py3"
      elif [ -n "${BASE_IMAGE:-}" ]; then
        EXTRA_ARGS="--build-arg BASE_IMAGE=$BASE_IMAGE"
      fi
    fi
    docker buildx build --platform "linux/$arch" \
      -f "${DFILE[$comp]}" -t "hengshu/$comp:latest" \
      --output "type=docker,dest=dist/$comp-$suffix.tar" \
      $EXTRA_ARGS \
      ${NODE_IMAGE:+--build-arg NODE_IMAGE=$NODE_IMAGE} \
      "${CTX[$comp]}"
  done
done

ls -la dist/
echo "OK：气隙环境依次 docker load < dist/<comp>-<arch>.tar 即可"

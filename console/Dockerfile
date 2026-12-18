# 控制台：前端构建 → 后端运行时（多架构：amd64 管理节点 / arm64 管理节点）
# 构建上下文 = 仓库根（libs/hslicense 授权校验库随包——license_guard/license_api 的
# parents[N] 路径推导依赖「<root>/<console>/<backend>/<app>」层级，容器内布局镜像仓库结构）
ARG NODE_IMAGE=node:20-slim
FROM ${NODE_IMAGE} AS frontend
WORKDIR /fe
COPY console/frontend/package.json console/frontend/package-lock.json* ./
RUN npm install --no-audit --no-fund
COPY console/frontend/ ./
RUN npm run build

FROM python:3.11-slim
WORKDIR /opt/hengshu/console/backend
COPY console/backend/requirements.txt .
ARG PIP_INDEX=https://mirrors.aliyun.com/pypi/simple/
RUN pip install --no-cache-dir -i ${PIP_INDEX} -r requirements.txt
# docker CLI 静态二进制（管理宿主 docker：语义引擎 ollama 以兄弟容器部署，socket 由安装器挂载）
# 二进制由 build-all-tars.sh 预置到 console/bin/（构建宿主网络比 buildx VM 稳得多）
ARG TARGETARCH
COPY console/bin/docker-${TARGETARCH} /usr/local/bin/docker
COPY console/backend/app ./app
COPY libs /opt/hengshu/libs
COPY --from=frontend /fe/dist /opt/hengshu/console/static
EXPOSE 8080
ENV STATIC_DIR=/opt/hengshu/console/static
HEALTHCHECK --interval=10s --timeout=3s --retries=5 \
  CMD python -c "import urllib.request;urllib.request.urlopen('http://localhost:8080/api/healthz')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]

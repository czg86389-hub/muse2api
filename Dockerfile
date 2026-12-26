# muse2api 运行镜像（Alpine 最小化版）。
# 与原 python:3.11-slim-bookworm 版本保持完全相同的运行行为：
#   同样的环境变量 / 端口 / 数据卷 / ENTRYPOINT(tini) / 启动命令，
#   同样提供 Chromium、FFmpeg、中文字体、git、curl。
# 区别只在基础镜像与构建方式：编译工具链只存在于 builder 阶段，最终镜像不含 gcc。
#
# 镜像由 .github/workflows/docker-publish.yml 自动构建并推送到 GHCR 与 Docker Hub。

ARG PYTHON_IMAGE=python:3.11-alpine3.25

# ---------- builder：只用来安装 Python 依赖 ----------
FROM ${PYTHON_IMAGE} AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build

# requirements.txt 里的依赖都带 musllinux wheel，正常不会触发编译；
# 保留工具链只是为了将来某个依赖只发 sdist 时构建仍然成功，它不会进入最终镜像。
RUN apk add --no-cache build-base libffi-dev

COPY requirements.txt ./

RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install --no-cache-dir --upgrade pip \
 && /opt/venv/bin/pip install --no-cache-dir -r requirements.txt

# ---------- runtime：最终镜像 ----------
FROM ${PYTHON_IMAGE} AS runtime

ENV PYTHONUNBUFFERED=1 \
    PATH=/opt/venv/bin:$PATH \
    MUSE2API_HOME=/app \
    MUSE2API_HOST=0.0.0.0 \
    MUSE2API_PORT=18610 \
    MUSE2API_CHROMIUM=/usr/bin/chromium \
    MUSE2API_CDP_PORT=19210

ARG BUILD_SHA=
ENV MUSE2API_BUILD_SHA=$BUILD_SHA
LABEL org.opencontainers.image.revision=$BUILD_SHA

WORKDIR /app

# Debian 包到 Alpine 包的对应关系：
#   chromium           -> chromium
#   ffmpeg             -> ffmpeg
#   fonts-wqy-zenhei   -> font-wqy-zenhei（中文字体）
#   fonts-freefont-ttf -> font-freefont
#   procps             -> procps-ng
#   tini               -> tini（Alpine 装在 /sbin，这里补 /usr/bin/tini 软链以保持 ENTRYPOINT 不变）
RUN apk add --no-cache \
        chromium \
        ffmpeg \
        font-wqy-zenhei \
        font-freefont \
        procps-ng \
        tini \
        curl \
        git \
        ca-certificates \
 && ln -sf "$(command -v tini)" /usr/bin/tini \
 && rm -rf /var/cache/apk/* /tmp/*

# Python 依赖（来自 builder 阶段的 venv）
COPY --from=builder /opt/venv /opt/venv

# 复制代码与必要目录
COPY admin.html app.py cdp.py config.py engine.py store.py proxy.py generation_timing.py thumbnails.py version.json ./
COPY deploy/ ./deploy/
COPY extension/ ./extension/
COPY tools/ ./tools/

# 创建持久化数据目录
RUN mkdir -p /app/data/media /app/data/downloads /root/muse2api-profiles

ENV MUSE2API_DOCKER=1
VOLUME ["/app/data"]

EXPOSE 18610

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "uvicorn", "app:app", "--host", "0.0.0.0", "--port", "18610"]

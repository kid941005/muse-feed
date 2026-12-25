# Muse 动态推送服务 · 运行镜像（python:3.12-slim，非 root 用户运行）
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    FEED_DATA_DIR=/data \
    FEED_PORT=8080

WORKDIR /app

# 依赖单独一层，代码变更不触发重装依赖
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY templates ./templates
COPY static ./static

# 固定 uid/gid 的非 root 运行用户；/data 在镜像内归属该用户（命名卷会继承属主）
RUN groupadd --system --gid 10001 muse \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /app --shell /usr/sbin/nologin muse \
    && mkdir -p /data/images /data/backup \
    && chown -R 10001:10001 /data /app

USER 10001:10001

EXPOSE 8080
VOLUME ["/data"]

# 不依赖 curl/wget，直接用 Python 标准库探活（端口跟随 FEED_PORT）
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; r = urllib.request.urlopen('http://127.0.0.1:%s/healthz' % os.environ.get('FEED_PORT', '8080'), timeout=4); raise SystemExit(0 if r.status == 200 else 1)"]

CMD ["python", "-m", "app"]

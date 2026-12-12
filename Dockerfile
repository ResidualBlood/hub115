# hub115 — 100% 纯 Python 标准库、零第三方依赖的 115 STRM 同步与 Emby 302 播放中枢
# 支持 linux/amd64 与 linux/arm64，构建过程无需 pip install，秒级成镜像
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONIOENCODING=utf-8 \
    PYTHONPATH=/app \
    TZ=Asia/Shanghai \
    HUB115_CONFIG_DIR=/config \
    HUB115_CONFIG=/config/config.json \
    P115_COOKIE=/config/cookies-115.txt \
    P115_OPEN_TOKEN=/config/open-token-115.json

WORKDIR /app

# 仅拷贝纯源码，绝不包含任何本地配置/Cookie/数据库（配合 .dockerignore 双重兜底）
COPY api115/ /app/api115/
COPY hub115/ /app/hub115/
COPY docker/entrypoint.py /app/docker/entrypoint.py
COPY pyproject.toml README.md /app/

RUN python3 -m compileall -q /app/api115 /app/hub115 /app/docker/entrypoint.py \
    && mkdir -p /config /strm

# 8115: Web 管理面板 | 8097: Emby 302 播放反代（含 /hub/ 自助中心） | 8098: MediaInfo 本机 302 网关
EXPOSE 8115 8097 8098

VOLUME ["/config", "/strm"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8115/health', timeout=3)" || exit 1

ENTRYPOINT ["python3", "/app/docker/entrypoint.py"]

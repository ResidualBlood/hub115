# hub115 — 核心功能 100% 纯 Python 标准库的 115 STRM 同步与 Emby 302 播放中枢
# 支持 linux/amd64 与 linux/arm64；仅可选的 SMB/SFTP 挂载驱动（WITH_REMOTE_FS=1，默认开启）会 pip 安装 paramiko / smbprotocol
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

# 集成官方 MediaArea 最新版 MediaInfo CLI（支持 amd64/arm64 与 libcurl Range 零全量下载探测；传 --build-arg WITH_MEDIAINFO=0 可构建精简版）
ARG WITH_MEDIAINFO=1
ARG MEDIAAREA_REPO_DEB=https://mediaarea.net/repo/deb/repo-mediaarea_1.0-27_all.deb
ARG MEDIAAREA_REPO_SHA256=b0a5cf749d9e3cdc57eb8ecced1df5d1771281369cb8199e6b98a445b6ff0f9f
RUN if [ "$WITH_MEDIAINFO" = "1" ]; then set -eux; \
      test -n "$MEDIAAREA_REPO_SHA256"; \
      python3 -c "import urllib.request,sys;urllib.request.urlretrieve(sys.argv[1],'/tmp/ma.deb')" "$MEDIAAREA_REPO_DEB"; \
      echo "$MEDIAAREA_REPO_SHA256  /tmp/ma.deb" | sha256sum -c -; \
      apt-get update && apt-get install -y --no-install-recommends ca-certificates /tmp/ma.deb; \
      apt-get update && apt-get install -y --no-install-recommends mediainfo; \
      rm -rf /var/lib/apt/lists/* /tmp/ma.deb; \
      mediainfo --Version; \
    fi

# 可选集成 SMB / SFTP 远程挂载驱动（paramiko + smbprotocol；传 --build-arg WITH_REMOTE_FS=0 可构建零第三方依赖精简版）
ARG WITH_REMOTE_FS=1
RUN if [ "$WITH_REMOTE_FS" = "1" ]; then set -eux; \
      pip install --no-cache-dir paramiko smbprotocol; \
    fi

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

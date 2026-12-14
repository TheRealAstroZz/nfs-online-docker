# NFS Online Server (U2 / Most Wanted / Carbon) - container image
#
# Build on the Docker host (e.g. ZimaOS via SSH):
#   docker build -t nfs-online-server:latest .
#
# The image is only a runtime. docker-compose.yml bind-mounts the code from
# the host (src/ -> /app), so code updates need no rebuild: use
# docker/update.sh. The copy below is only a fallback for running the image
# without that mount.
#
# Prebuilt Windows ASI client plug-ins in clients/*/ are served to players by
# the web portal (port 20980) together with the 32-bit Ultimate ASI Loader.

FROM python:3.12-slim

ARG DEBIAN_FRONTEND=noninteractive
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NO_COLOR=1 \
    NFS_APP_ROOT=/app

WORKDIR /app
COPY . /app

# Pristine copies of everything that lives on a volume. The entrypoint seeds
# empty volumes from here and adds new default files after upgrades without
# overwriting anything the administrator changed.
RUN mkdir -p /opt/nfs-defaults \
    && cp -a /app/config /app/data /app/clients /opt/nfs-defaults/ \
    && install -m 0755 /app/docker/nfs /usr/local/bin/nfs \
    && chmod 0755 /app/docker/entrypoint.py \
    && python -m compileall -q /app/server /app/portal /app/nfs_online.py \
    && python /app/nfs_online.py check >/dev/null

VOLUME ["/app/config", "/app/data", "/app/clients", "/app/logs"]

# Documented ports (with network_mode: host these are informational only).
EXPOSE 13505/tcp 20921/tcp 20922/tcp 20923/tcp 30920/tcp 30921/tcp \
       18210/tcp 18215/tcp 9000/tcp 20980/tcp 20000/udp 19119/udp

HEALTHCHECK --interval=30s --timeout=10s --start-period=40s --retries=3 \
    CMD ["python", "/app/docker/entrypoint.py", "--healthcheck"]

ENTRYPOINT ["/usr/bin/tini", "-s", "--", "python", "/app/docker/entrypoint.py"]

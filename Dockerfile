# syntax=docker/dockerfile:1

# ---- build: compile libvirt-python against Debian's libvirt headers --------------------------
FROM python:3.12-slim AS build
RUN apt-get update \
 && apt-get install -y --no-install-recommends gcc libc6-dev pkg-config libvirt-dev \
 && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY pyproject.toml README.md ./
COPY src ./src
# The Python binding must not be newer than the C library it is built against, so pin it to
# the libvirt version shipped by the base image. It speaks the stable RPC protocol to the
# host's libvirtd, so the host may run a different libvirt version.
RUN pip install "libvirt-python==$(pkg-config --modversion libvirt)" . \
 && python -c "import libvirt, libvirt_qemu, vmdoze"

# ---- runtime: no compiler, just the libvirt client library -----------------------------------
FROM python:3.12-slim
LABEL org.opencontainers.image.title="vmdoze" \
      org.opencontainers.image.description="Least-privilege MCP server to wake and hibernate allowlisted libvirt VMs" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/nicholasfulton/vmdoze"
RUN apt-get update \
 && apt-get install -y --no-install-recommends libvirt0 \
 && rm -rf /var/lib/apt/lists/* \
 # uid 99 / gid 100 = nobody:users on Unraid; the libvirt socket there is root:100 mode 0770.
 && useradd --uid 99 --gid 100 --home-dir /home/vmdoze --create-home --shell /usr/sbin/nologin vmdoze \
 && mkdir -p /data/hold /config \
 && chown 99:100 /data /data/hold
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/home/vmdoze \
    PORT=8000
USER 99:100
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/healthz', timeout=4)" || exit 1
ENTRYPOINT ["vmdoze"]

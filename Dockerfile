FROM ubuntu:24.04

ENV DEBIAN_FRONTEND=noninteractive
# Output is streamed to a web UI, not a terminal — colour codes are just noise.
ENV NO_COLOR=1

RUN apt-get update && apt-get install -y \
    curl \
    git \
    vim \
    htop \
    jq \
    bind9-dnsutils \
    traceroute \
    iputils-tracepath \
    inetutils-traceroute \
    iptables \
    net-tools \
    iputils-ping \
    iproute2 \
    nmap \
    tcpdump \
    tinyproxy \
    screen \
    dnsmasq \
    dante-server \
    openfortivpn \
    expect \
    ca-certificates \
    gnupg \
    python3 \
    python3-venv \
    && rm -rf /var/lib/apt/lists/*

# snx-rs (CheckPoint VPN)
# Pinned: the apt repo only ever carries the newest release, so an unpinned
# build silently changes VPN client version between rebuilds. 6.2.4 accepted
# credentials against a corporate gateway and then dropped the tunnel with
# "unexpected EOF"; 6.1.0 is the version known to work. Override with
# --build-arg SNX_RS_VERSION=x.y.z, or set it empty to track the apt repo.
ARG SNX_RS_VERSION=6.1.0
RUN if [ -n "$SNX_RS_VERSION" ]; then \
        arch="$(dpkg --print-architecture)"; \
        case "$arch" in \
            arm64) asset="linux-arm64" ;; \
            amd64) asset="linux-x86_64" ;; \
            *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
        esac; \
        curl -fsSL -o /tmp/snx-rs.deb \
            "https://github.com/ancwrd1/snx-rs/releases/download/v${SNX_RS_VERSION}/snx-rs-v${SNX_RS_VERSION}-${asset}.deb"; \
        apt-get update; \
        apt-get install -y /tmp/snx-rs.deb; \
        rm -f /tmp/snx-rs.deb; \
    else \
        curl -fsSL -o /etc/apt/sources.list.d/snx-rs.sources \
            https://ancwrd1.github.io/snx-rs/snx-rs.sources; \
        apt-get update; \
        apt-get install -y snx-rs; \
    fi \
    && rm -rf /var/lib/apt/lists/*

# Docker CLI (for FortiClient — uses host daemon via mounted socket)
RUN curl -fsSL https://download.docker.com/linux/ubuntu/gpg \
    | gpg --dearmor -o /usr/share/keyrings/docker-archive-keyring.gpg \
    && echo "deb [arch=$(dpkg --print-architecture) signed-by=/usr/share/keyrings/docker-archive-keyring.gpg] \
    https://download.docker.com/linux/ubuntu noble stable" \
    > /etc/apt/sources.list.d/docker.list \
    && apt-get update \
    && apt-get install -y docker-ce-cli \
    && rm -rf /var/lib/apt/lists/*

# ProcWatch — VPN process watchdog
COPY procwatch/requirements.txt /opt/procwatch/requirements.txt
RUN python3 -m venv /opt/procwatch/.venv \
    && /opt/procwatch/.venv/bin/pip install --no-cache-dir -r /opt/procwatch/requirements.txt
COPY procwatch/main.py procwatch/manager.py procwatch/config.py procwatch/gateway.py /opt/procwatch/
COPY procwatch/templates/ /opt/procwatch/templates/

RUN mkdir -p /root/.config/snx-rs /run/tinyproxy /var/log/tinyproxy /var/lib/procwatch \
    && chown tinyproxy:tinyproxy /run/tinyproxy /var/log/tinyproxy

# VPN control scripts
COPY scripts/ /opt/vpn/
RUN chmod +x /opt/vpn/*.sh

# static configs — all mountable from host to override
COPY config/dnsmasq.conf /config/dnsmasq.conf
COPY config/danted.conf /config/danted.conf
COPY config/procwatch-checkpoint.yaml /config/procwatch-checkpoint.yaml
COPY config/procwatch-forticlient.yaml /config/procwatch-forticlient.yaml
COPY config/proxy.pac /config/proxy.pac
COPY config/tinyproxy.conf /config/tinyproxy.conf

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

EXPOSE 8080 1080 8888
# 8080 - proxy.pac
# 1080 - dante
# 8888 - tinyproxy

# Container liveness only. /health is service readiness (VPN + proxies up) and
# would mark the container unhealthy whenever the tunnel is simply not dialed.
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD curl -sf http://localhost:8080/alive || exit 1

ENTRYPOINT ["/entrypoint.sh"]

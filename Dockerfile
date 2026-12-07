# checkov:skip=CKV_DOCKER_3: s6 init coordinates multiple bundled services before they drop privileges, so this image does not use a single final USER instruction
# checkov:skip=CKV_DOCKER_7: the qdrant helper stage is pinned by immutable digest instead of a mutable tag
# checkov:skip=CKV_DOCKER_9: package versions are resolved with apt-cache madison before apt-get install
FROM jsonbored/aio-base:s6-3.2.3.2@sha256:9de69e8bae1aafc57653274fcc2ae363b0de78c63875c4b1d2dd752f8b759937 AS aio-base

FROM node:24-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS ui-builder

# Enable corepack for pnpm
RUN corepack enable

WORKDIR /build/ui
# Copy package files first to cache dependencies
COPY openmemory/openmemory/ui/package.json openmemory/openmemory/ui/pnpm-lock.yaml* ./
RUN pnpm install --frozen-lockfile || npm install

# Copy source and build
COPY openmemory/openmemory/ui/ ./
# Route browser traffic back through the single published UI port.
COPY docker/next.config.mjs /build/ui/next.config.mjs
# Show every app under its own name instead of "Default" for clients the upstream UI does not list.
COPY docker/ui/source-app.tsx /build/ui/components/shared/source-app.tsx
ENV NEXT_TELEMETRY_DISABLED=1
ENV NEXT_PUBLIC_API_URL=/openmemory-api
ENV NEXT_PUBLIC_USER_ID=default_user
RUN pnpm build || npm run build

# Bundled Qdrant v1.20.2. Qdrant reads storage written by the previous minor version
# only, so the image also carries every intermediate minor (v1.18.3, v1.19.2) and
# /etc/mem0-aio/qdrant-step-upgrade.sh walks an older store through them on boot.
FROM qdrant/qdrant@sha256:0bd98fa7977f1e75694779359ca4e212822e5a71334e28421182f72f209d5286 AS qdrant-1-18
FROM qdrant/qdrant@sha256:b7b0444c4c351c970b98e90a6f89c2ee4287c65b44e52b4cb503fa5b2aa927ad AS qdrant-1-19
FROM qdrant/qdrant@sha256:d277592721d2e3b73f9b797b53cf05e6a5bb2134f6d13fdbda4ca51782afbcac AS qdrant-bin

FROM ubuntu:26.04@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd AS runtime-base
COPY --from=qdrant-bin /etc/ssl/certs /etc/ssl/certs
COPY --from=qdrant-bin /etc/ca-certificates.conf /etc/ca-certificates.conf
COPY --from=qdrant-bin /usr/share/ca-certificates /usr/share/ca-certificates
COPY docker/normalize-apt-sources.sh /usr/local/bin/normalize-apt-sources

# Install system dependencies, python, nodejs
ENV DEBIAN_FRONTEND=noninteractive
ENV PIP_NO_CACHE_DIR=1
ENV PIP_DISABLE_PIP_VERSION_CHECK=1
ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
SHELL ["/bin/bash", "-o", "pipefail", "-c"]
# Normalize only official Ubuntu archive URIs to HTTPS and fail closed before
# package metadata is fetched.
# hadolint ignore=DL3008
RUN printf 'Acquire::Retries "3";\nAcquire::Queue-Mode "host";\nAcquire::ForceIPv4 "true";\nAcquire::http::Pipeline-Depth "0";\nAcquire::https::Pipeline-Depth "0";\nAcquire::http::Timeout "20";\nAcquire::https::Timeout "20";\nAcquire::https::CaInfo "/etc/ssl/certs/ca-certificates.crt";\nAcquire::https::Verify-Peer "true";\nAcquire::https::Verify-Host "true";\nAcquire::Check-Valid-Until "true";\nAcquire::AllowInsecureRepositories "false";\nAcquire::AllowDowngradeToInsecureRepositories "false";\nAPT::Update::Error-Mode "any";\n' > /etc/apt/apt.conf.d/80-retries && \
    chmod +x /usr/local/bin/normalize-apt-sources && \
    grep -Rqs '^Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg' /etc/apt && \
    /usr/local/bin/normalize-apt-sources && \
    apt_update_ok=0 && \
    for attempt in 1 2 3; do \
        if apt-get update; then apt_update_ok=1; break; fi; \
        rm -rf /var/lib/apt/lists/*; \
        sleep "$((attempt * 3))"; \
    done && \
    test "${apt_update_ok}" = "1" && \
    required_packages=( \
        ca-certificates \
        curl \
        xz-utils \
        tzdata \
        python3 \
        python3-pip \
        python3-venv \
        patch \
        libunwind8 \
    ) && \
    install_packages=() && \
    for package in "${required_packages[@]}"; do \
        version="$(apt-cache madison "${package}" | awk 'NR==1 {print $3}')"; \
        if [[ -z "${version}" ]]; then \
            echo "unable to resolve apt package version: ${package}" >&2; \
            exit 1; \
        fi; \
        install_packages+=("${package}=${version}"); \
    done && \
    apt-get install -y --no-install-recommends "${install_packages[@]}" \
    && rm -rf /var/lib/apt/lists/*

FROM runtime-base AS runtime
ARG UPSTREAM_VERSION=v2.2.1
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Install Node.js 24 to match the UI builder runtime.
RUN curl -fsSL https://deb.nodesource.com/setup_24.x -o /tmp/nodesource_setup.sh && \
    bash /tmp/nodesource_setup.sh && \
    rm -f /tmp/nodesource_setup.sh && \
    apt-get install -y --no-install-recommends nodejs="$(apt-cache madison nodejs | awk 'NR==1 {print $3}')" && \
    rm -rf /var/lib/apt/lists/*

# Setup python virtual environment
RUN python3 -m venv /opt/venv
ENV PATH="/opt/venv/bin:$PATH"

COPY --from=qdrant-bin /qdrant/qdrant /usr/local/bin/qdrant
COPY --from=qdrant-bin /qdrant/config /qdrant/config
COPY --from=qdrant-bin /qdrant/static /qdrant/static
COPY --from=qdrant-1-18 /qdrant/qdrant /usr/local/lib/mem0-aio/qdrant-1.18/qdrant
COPY --from=qdrant-1-18 /qdrant/config /usr/local/lib/mem0-aio/qdrant-1.18/config
COPY --from=qdrant-1-19 /qdrant/qdrant /usr/local/lib/mem0-aio/qdrant-1.19/qdrant
COPY --from=qdrant-1-19 /qdrant/config /usr/local/lib/mem0-aio/qdrant-1.19/config

# Install S6 Overlay
# Shared, pinned s6-overlay from the fleet aio-base overlay.
COPY --from=aio-base /aio-overlay/ /

# Setup App Directory
WORKDIR /app

# Copy API files
COPY openmemory/openmemory/api/ /app/api/
COPY docker/patches/ /tmp/patches/
WORKDIR /app/api
# This OpenMemory source uses the MCP v1 FastMCP and SSE server APIs.
RUN patch -l -p2 < /tmp/patches/openmemory-api.patch && \
    pip install -r requirements.txt "mem0ai==${UPSTREAM_VERSION#v}" "google-genai>=1.0.0" "mcp[cli]==1.30.0" && \
    python -c 'from mcp.server.fastmcp import FastMCP' && \
    rm -rf /tmp/patches
WORKDIR /app

# Copy standalone UI runtime from Stage 1
COPY --from=ui-builder /build/ui/public /app/ui/public
COPY --from=ui-builder /build/ui/.next/standalone /app/ui/
COPY --from=ui-builder /build/ui/.next/static /app/ui/.next/static
COPY --from=ui-builder /build/ui/entrypoint.sh /app/ui/entrypoint.sh
RUN sed -i 's|cd /app|cd /app/ui|' /app/ui/entrypoint.sh
COPY openmemory/openmemory/backup-scripts/ /app/backup-scripts/

# Setup S6 configuration
COPY rootfs/ /
RUN rm -rf \
    /etc/s6-overlay/s6-rc.d/fastapi \
    /etc/s6-overlay/s6-rc.d/nextjs \
    /etc/s6-overlay/s6-rc.d/qdrant && \
    rm -f \
    /etc/s6-overlay/s6-rc.d/user/contents.d/fastapi \
    /etc/s6-overlay/s6-rc.d/user/contents.d/nextjs \
    /etc/s6-overlay/s6-rc.d/user/contents.d/qdrant && \
    chmod +x /app/ui/entrypoint.sh && \
    find /app/backup-scripts -type f -name "*.sh" -exec chmod +x {} \; && \
    find /etc/cont-init.d -type f -exec chmod +x {} \; && \
    find /etc/services.d -type f -name "run" -exec chmod +x {} \;

# Set environment variables for services
ENV QDRANT__STORAGE__STORAGE_PATH=/mem0/storage
ENV QDRANT__TELEMETRY_DISABLED=true
ENV RUN_MODE=production
ENV QDRANT_HOST=127.0.0.1
ENV QDRANT_PORT=6333
ENV DATABASE_URL=sqlite:////mem0/storage/openmemory.db
ENV NEXT_TELEMETRY_DISABLED=1
ENV NEXT_PUBLIC_API_URL=/openmemory-api
ENV NEXT_PUBLIC_USER_ID=default_user
ENV USER=default_user
ENV MEM0_API_HOST=127.0.0.1
ENV MEM0_MCP_HOST=127.0.0.1
# Mem0's SDK reports usage to its PostHog unless told not to, and keeps its history
# database under MEM0_DIR (default ~/.mem0, lost on every container recreate).
ENV MEM0_TELEMETRY=False
ENV MEM0_DIR=/mem0/storage/mem0
ENV HOST="0.0.0.0"
ENV PORT="3000"

# Volumes
VOLUME ["/mem0/storage"]

# Expose ports: UI (3000), Qdrant (6333) and MCP alone (8766). The full API (8765) and
# the MCP listener bind to localhost by default; 8766 serves only its /mcp/ routes.
EXPOSE 3000 6333 8766

ENV S6_CMD_WAIT_FOR_SERVICES_MAXTIME=300000
ENV S6_BEHAVIOUR_IF_STAGE2_FAILS=2

HEALTHCHECK --interval=30s --timeout=10s --start-period=90s --retries=5 \
  CMD sh -lc 'IP=$(hostname -i | awk "{print \$1}"); curl -fsS "http://${IP}:3000/" >/dev/null || exit 1'

# Start s6 init
ENTRYPOINT ["/init"]

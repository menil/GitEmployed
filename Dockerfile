# Stage 1: Build pdf-vdiff Rust CLI and download pdfium shared library
# Uses the official rust:1-slim-bookworm (Rust 1.x stable) pinned by immutable digest
FROM rust:1-slim-bookworm@sha256:24707e70a4f1e23d9a7b25202ec43126d28a52294b96aad5c670df1fd1f1d400 AS rust-builder
ARG TARGETARCH
WORKDIR /build

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    ca-certificates \
    pkg-config \
    unzip \
    && rm -rf /var/lib/apt/lists/*

# The pdf-vdiff and PDFium versions live in manifests under docker/ because
# Dependabot can upgrade those but not Dockerfile ARGs.
COPY docker/pdf-vdiff/Cargo.toml pins/Cargo.toml
RUN --mount=type=cache,target=/usr/local/cargo/registry \
    --mount=type=cache,target=/usr/local/cargo/git \
    version="$(sed -n 's/^pdf-vdiff = "=\(.*\)"$/\1/p' pins/Cargo.toml)" && \
    test -n "${version}" && \
    cargo install pdf-vdiff --version "${version}" --locked --root /opt/pdf-vdiff

COPY docker/pdfium/pdfium.csproj pins/pdfium.csproj
RUN version="$(sed -n 's/.*Include="bblanchon.PDFium.Linux" Version="\([^"]*\)".*/\1/p' pins/pdfium.csproj)" && \
    test -n "${version}" && \
    case "${TARGETARCH:-amd64}" in \
      "arm64") PDFIUM_ARCH="arm64" ;; \
      *)       PDFIUM_ARCH="x64" ;; \
    esac && \
    curl -fsSL -o pdfium.nupkg "https://api.nuget.org/v3-flatcontainer/bblanchon.pdfium.linux/${version}/bblanchon.pdfium.linux.${version}.nupkg" && \
    unzip -j pdfium.nupkg "runtimes/linux-${PDFIUM_ARCH}/native/libpdfium.so" -d /opt/pdf-vdiff/lib/

# Stage 2: Base runner environment
# Minimal shared environment with Python 3.14, git, gh, curl, and uv (pinned by digest)
FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS runner-base

# Prevent interactive prompts during apt package installation
ENV DEBIAN_FRONTEND=noninteractive

# Install minimal system dependencies for git CLI, gh CLI, and curl
RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    gh \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Install uv for ultra-fast python package installation
COPY --from=ghcr.io/astral-sh/uv@sha256:4a1f3666816dafadd20ceb71eac9a7d56d7ef30279f7d64048519ab901ada336 /uv /uvx /bin/

# Set the project environment to target system Python
ENV UV_PROJECT_ENVIRONMENT=/usr/local

# Stage 3: Full runner tools (Chromium, Bun, resumed, and pdf-vdiff)
# Pre-installs heavy PDF rendering dependencies independently of app code to preserve layer cache
FROM runner-base AS full-tools

# Install system dependencies for just, fontconfig, and Chromium (+ sandbox helper)
# for headless PDF export via resumed/Puppeteer.
RUN apt-get update && apt-get install -y --no-install-recommends \
    shellcheck \
    fonts-dejavu \
    fonts-liberation \
    chromium \
    chromium-sandbox \
    && rm -rf /var/lib/apt/lists/*

# Unprivileged account for running Chromium (see the `bun add -g` step below).
RUN useradd --create-home --shell /bin/sh pptruser

# Install Casey's 'just' command runner
RUN curl --proto '=https' --tlsv1.2 -sSf https://just.systems/install.sh | bash -s -- --to /usr/local/bin

# Install Bun: the JS runtime/package manager for the JSON Resume `resumed`
# CLI. Bun is npm-registry-compatible and ships its own npx equivalent, so no
# separate Node/npm is needed.
COPY --from=oven/bun@sha256:ec06c3b6cea04192ae6770c434f668ca41d343ad19fa6472216c7b48be39c598 /usr/local/bin/bun /usr/local/bin/bunx /usr/local/bin/

# Install pdf-vdiff binary and pdfium library from builder stage
COPY --from=rust-builder /opt/pdf-vdiff/bin/pdf-vdiff /usr/local/bin/pdf-vdiff
COPY --from=rust-builder /opt/pdf-vdiff/lib/libpdfium.so /usr/local/lib/libpdfium.so
RUN ldconfig

# Point Puppeteer (used by `resumed export`) at the apt-installed Chromium
# above instead of downloading its own bundled copy.
ENV PUPPETEER_SKIP_DOWNLOAD=true
ENV PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium

# Install Bun's global packages under /opt/bun rather than the default ~/.bun
ENV BUN_INSTALL=/opt/bun
ENV PATH="/opt/bun/bin:${PATH}"

# Install resumed, puppeteer, and the pinned default resume theme as global Bun packages
RUN bun add -g resumed@7.0.0 puppeteer@25.11.0 @jsonresume/jsonresume-theme-professional@1.0.22 \
    && chmod -R a+rX /opt/bun

# Stage 4: Slim runner image
# Lightweight runner with Python 3.14 and GitEmployed CLI pre-installed
FROM runner-base AS slim

WORKDIR /workspace

# Install third-party dependencies first, from the manifests alone, so this
# expensive layer is cached until pyproject.toml or uv.lock change rather than
# on every source edit.
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# Then copy the project so uv can build and install it. README.md is required:
# pyproject.toml declares it as the package readme, so the build fails without it.
COPY README.md ./
COPY src ./src

# Install the project system-wide, so the gitemployed CLI runs from any working
# directory without PYTHONPATH or a src/ checkout
RUN uv sync --frozen

# Stage 5: Full runner image (default)
# Complete runner with full PDF export, visual diffing, and GitEmployed CLI pre-installed
FROM full-tools AS full

WORKDIR /workspace

# Install third-party dependencies first so this layer is cached across source
# edits (see the slim stage).
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project

# Then copy the project so uv can build and install it.
COPY README.md ./
COPY src ./src

# Install the project system-wide
RUN uv sync --frozen

FROM python:3.12.10-bookworm

# pipefail: a failed `curl | bash` must fail the build instead of silently piping nothing
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

# Headless Chromium for scripts/page_shots.py, with its system libraries and a Chinese font (`--with-deps`).
# - Playwright only starts the browser build of its own version: change this version, pyproject.toml and uv.lock together.
# - Kept above `COPY uv:latest` and installed with pip, so that a new uv release doesn't download the browser again.
# - The venv is only the installer; `uv sync` (postCreateCommand) installs the Python package itself.
ARG PLAYWRIGHT_VERSION=1.66.1
ENV PLAYWRIGHT_BROWSERS_PATH=/ms-playwright
RUN python -m venv /tmp/playwright \
    && /tmp/playwright/bin/pip install --no-cache-dir "playwright==${PLAYWRIGHT_VERSION}" \
    && /tmp/playwright/bin/playwright install --with-deps --only-shell chromium \
    && chmod -R a+rX "${PLAYWRIGHT_BROWSERS_PATH}" \
    && rm -rf /tmp/playwright /var/lib/apt/lists/*

# Copy uv binary directly from the official Astral image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

# Install minimal system utilities and create vscode user with Bash
RUN apt-get update && apt-get install -y --no-install-recommends \
    git curl wget sudo ca-certificates procps lsof less unzip \
    && useradd -m -s /bin/bash vscode \
    && mkdir -p /etc/sudoers.d \
    && echo "vscode ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/vscode \
    && chmod 0440 /etc/sudoers.d/vscode \
    && rm -rf /var/lib/apt/lists/*

USER vscode
WORKDIR /home/vscode

# Pre-create directories for persistent volumes and install Antigravity CLI (`agy` -> ~/.local/bin)
# https://antigravity.google/docs/cli/install
RUN mkdir -p /home/vscode/.claude \
    /home/vscode/.gemini \
    /home/vscode/.cache/uv \
    /home/vscode/.vscode-server/extensions \
    && curl -fsSL https://antigravity.google/cli/install.sh | bash \
    && test -x /home/vscode/.local/bin/agy

WORKDIR /workspace

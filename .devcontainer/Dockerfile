FROM python:3.12.10-bookworm

# Copy uv binary directly from the official Astral image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

# pipefail: a failed `curl | bash` must fail the build instead of silently piping nothing
SHELL ["/bin/bash", "-o", "pipefail", "-c"]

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

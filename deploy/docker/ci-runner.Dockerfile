# Local CI runner for scripts/local_ci.py (compose profile `ci`).
# Python 3.12 base plus uv-managed 3.10/3.11/3.13 (local_ci finds them with
# `uv python find`) and git (local_ci needs merge-base and worktrees).
# Trees, caches and logs live on the /ci bind mount (/mnt/data1/openbb-ci).

FROM python:3.12-slim

ARG UV_VERSION=0.9.5

ENV UV_PYTHON_INSTALL_DIR=/opt/uv-python \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y git build-essential curl ca-certificates \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "uv==${UV_VERSION}" pyyaml \
    && uv python install 3.10 3.11 3.13 \
    && chmod -R a+rX /opt/uv-python

RUN groupadd --gid 1000 ci && useradd --uid 1000 --gid 1000 --home-dir /ci/home ci \
    && git config --system --add safe.directory '*'

COPY ci-run.sh /usr/local/bin/ci-run
RUN chmod 0755 /usr/local/bin/ci-run

USER ci
WORKDIR /ci
CMD ["sleep", "infinity"]

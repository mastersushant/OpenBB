# OpenBB portfolio stack image (Docker environment).
#
# Build context: the repository root of a `git archive` release.
# One image serves openbb-api, portfolio-api, portfolio-intel-ux,
# jobs-worker and mcp-server; compose picks the command per service.
#
# Packages are installed NON-editable. The package set is the full local
# dependency closure found during the #1311 live verification (the
# Windows installer list was missing platform_api, backtest, fmp,
# portfolio_utils and the router extensions).

ARG PYTHON_IMAGE=python:3.12-slim

###############################################################################
# Builder: compile wheels and create the virtual environment
###############################################################################
FROM ${PYTHON_IMAGE} AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_INPUT=1 \
    PYTHONDONTWRITEBYTECODE=1

RUN apt-get update \
    && apt-get install --no-install-recommends -y build-essential \
    && rm -rf /var/lib/apt/lists/*

RUN python -m venv /opt/venv
ENV PATH="/opt/venv/bin:${PATH}"

COPY openbb_platform /app/openbb_platform

WORKDIR /app
RUN pip install --upgrade pip setuptools wheel \
    && pip install \
        ./openbb_platform/core \
        ./openbb_platform/extensions/platform_api \
        ./openbb_platform/extensions/backtest \
        ./openbb_platform/providers/fmp \
        ./openbb_platform/providers/fmp_cached \
        ./openbb_platform/extensions/techtrade \
        ./openbb_platform/extensions/portfolio \
        ./openbb_platform/extensions/portfolio_intel \
        ./openbb_platform/extensions/mcp_server \
        ./openbb_platform/extensions/equity \
        ./openbb_platform/extensions/etf \
        ./openbb_platform/extensions/index \
        ./openbb_platform/extensions/news \
        ./openbb_platform/extensions/regulators \
        ./openbb_platform/extensions/technical \
        ./openbb_platform/extensions/regime \
        ./openbb_platform/tools/portfolio_utils
# Report (do not fail on) metadata conflicts between local packages.
RUN pip check || true

# Non-editable installs resolve openbb_portfolio's assets/ against
# site-packages (#1311 defect 4; the resolver fix was never merged).
# Point that path at the release source instead of patching code.
RUN site=$(python -c "import sysconfig; print(sysconfig.get_paths()['purelib'])") \
    && test ! -e "${site}/assets" \
    && ln -s /app/openbb_platform/extensions/portfolio/assets "${site}/assets"

# Generate the static `openbb` package once, at build time, so containers
# never write into site-packages (runtime sets OPENBB_AUTO_BUILD=false).
RUN HOME=/tmp/build-home python -c "import openbb; openbb.build()" \
    && rm -rf /tmp/build-home

###############################################################################
# Runtime
###############################################################################
FROM ${PYTHON_IMAGE} AS runtime

ARG OPENBB_REVISION=unknown
LABEL org.opencontainers.image.title="openbb-platform" \
      org.opencontainers.image.revision="${OPENBB_REVISION}"

ENV PATH="/opt/venv/bin:${PATH}" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/data \
    OPENBB_AUTO_BUILD=false \
    OPENBB_INSTALLED_SERVICE=true \
    OPENBB_REVISION=${OPENBB_REVISION}

# uid/gid 1000 matches the deploying user on the Docker host, so named volumes
# and backups stay owned by that user (no sudo needed to manage them).
RUN groupadd --gid 1000 openbb \
    && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home openbb \
    && mkdir -p /data/.openbb_platform \
    && chown -R openbb:openbb /data

COPY --from=builder /opt/venv /opt/venv
COPY --from=builder /app /app
COPY deploy/docker/healthcheck.py /usr/local/bin/openbb-healthcheck
COPY deploy/docker/entrypoint.sh /usr/local/bin/openbb-entrypoint

WORKDIR /app
USER openbb
VOLUME ["/data"]

ENTRYPOINT ["/usr/local/bin/openbb-entrypoint"]
CMD ["openbb-api", "--host", "0.0.0.0", "--port", "6900"]

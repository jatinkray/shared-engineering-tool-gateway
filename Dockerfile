# syntax=docker/dockerfile:1

# ---- builder: build the wheel once, with the build tooling kept out of the runtime image ----
FROM python:3.14-slim AS builder

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /build
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN python -m pip install pip==24.3.1 build==1.2.2.post1 \
    && python -m build --wheel --outdir /dist

# ---- runtime: slim image, installed wheel only, non-root ----
FROM python:3.14-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOST=0.0.0.0 \
    PORT=8000 \
    LOG_LEVEL=INFO \
    AUDIT_LOG_PATH=/app/var/invocations.jsonl

# Apply pending Debian security fixes so the image does not ship known fixable CVEs in OS packages.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/*

RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin gateway \
    && mkdir -p /app/var \
    && chown gateway:gateway /app/var

COPY --from=builder /dist/*.whl /tmp/
# Upgrade the base image's bundled setuptools past its known CVE fix; the gateway itself does not need it.
RUN python -m pip install --upgrade 'setuptools>=78.1.1' \
    && python -m pip install /tmp/*.whl \
    && rm -rf /tmp/*.whl

WORKDIR /app
USER gateway
EXPOSE 8000

# Standard library only, so curl is not needed in the slim image.
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ.get('PORT', '8000') + '/health', timeout=4)"]

# shared-tool-gateway-serve reads HOST and PORT and applies the JSON log config to uvicorn.
CMD ["shared-tool-gateway-serve"]

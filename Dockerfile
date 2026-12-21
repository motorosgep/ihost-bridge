# Multi-arch image for the SONOFF iHost (linux/arm/v7) and other hosts.
# Build locally:  docker buildx build --platform linux/arm/v7 -t <you>/ihost-bridge .
# The GitHub workflow in .github/workflows/docker.yml builds and pushes arm/v7, arm64 and amd64.

FROM python:3.14-slim AS builder
WORKDIR /src
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libffi-dev && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md ./
COPY bridge ./bridge
RUN pip wheel --no-cache-dir --wheel-dir /wheels .

FROM python:3.14-slim
LABEL org.opencontainers.image.title="ihost-bridge" \
      org.opencontainers.image.description="Bridge Midea and other appliances into a SONOFF iHost / eWeLink CUBE"
WORKDIR /app
# tzdata so a TZ environment variable (e.g. Europe/Budapest) gives local day boundaries for energy statistics
RUN apt-get update && apt-get install -y --no-install-recommends tzdata && rm -rf /var/lib/apt/lists/*
COPY --from=builder /wheels /wheels
RUN pip install --no-cache-dir /wheels/*.whl && rm -rf /wheels

ENV BRIDGE_DATA_DIR=/data \
    BRIDGE_PORT=9900 \
    CUBE_HOST=ihost \
    PYTHONUNBUFFERED=1
VOLUME ["/data"]
EXPOSE 9900 9901

CMD ["python", "-m", "bridge"]

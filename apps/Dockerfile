# syntax=docker/dockerfile:1
# One Dockerfile for every shop service. Build from the apps/ directory:
#   docker build --build-arg SERVICE=orders -t sentinel-orders apps/
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=10 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --uid 10001 --create-home app
WORKDIR /srv

ARG SERVICE
RUN test -n "$SERVICE" || (echo "--build-arg SERVICE=<name> is required" && false)

# Dependencies first so code changes don't invalidate the pip layer.
COPY shopcommon /tmp/shopcommon
COPY ${SERVICE}/requirements.txt /tmp/requirements.txt
# The pip cache mount survives between builds (and slow-network retries).
RUN --mount=type=cache,target=/root/.cache/pip \
    pip install /tmp/shopcommon -r /tmp/requirements.txt && rm -rf /tmp/shopcommon /tmp/requirements.txt

COPY ${SERVICE}/app ./app

# Build metadata: changes on every commit, so it comes last.
ARG GIT_SHA=dev
ARG BUILD_NUMBER=0
ARG APP_VERSION=1.0.0
ENV SERVICE_NAME=${SERVICE} \
    GIT_SHA=${GIT_SHA} \
    BUILD_NUMBER=${BUILD_NUMBER} \
    APP_VERSION=${APP_VERSION}
LABEL org.opencontainers.image.title="sentinel-${SERVICE}" \
      org.opencontainers.image.revision="${GIT_SHA}" \
      org.opencontainers.image.version="${APP_VERSION}"

USER 10001
EXPOSE 8000
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=2)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]

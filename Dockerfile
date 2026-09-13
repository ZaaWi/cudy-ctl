FROM python:3.12-alpine
LABEL org.opencontainers.image.title="cudy-collector" \
      org.opencontainers.image.description="Read-only LuCI telemetry collector for the Cudy LT18 -> MQTT cudy/#"

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml README.md ./
COPY cudy_collector ./cudy_collector

RUN pip install --no-cache-dir .

USER 10001:10001

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=3s --retries=3 \
    CMD wget -qO- http://127.0.0.1:8080/healthz || exit 1

ENTRYPOINT ["cudy-collector"]

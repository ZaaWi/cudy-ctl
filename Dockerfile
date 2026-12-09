FROM python:3.12-alpine
LABEL org.opencontainers.image.title="cudy-ctl" \
      org.opencontainers.image.description="Cudy LuCI router telemetry and control"

WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY pyproject.toml README.md ./
COPY cudy_ctl ./cudy_ctl
RUN python -m pip install --no-cache-dir '.[all]'

USER 10001:10001
EXPOSE 8080
ENTRYPOINT ["cudy-ctl"]
CMD ["daemon"]

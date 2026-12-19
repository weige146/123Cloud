# syntax=docker/dockerfile:1

# ---- Build the Vue admin web UI ----
FROM node:22-alpine AS web-build
WORKDIR /build/web
COPY desktop/web/package.json desktop/web/package-lock.json ./
RUN npm ci
COPY desktop/web/ ./
RUN npm run build

# ---- Runtime: FastAPI backend serving API + built web UI ----
FROM python:3.12-slim AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    TZ=Asia/Shanghai \
    DATA_DIR=/data \
    CLOUD123_HOST=0.0.0.0 \
    CLOUD123_PORT=8000 \
    CLOUD123_ADMIN_DIR=/app/web/dist

WORKDIR /app/backend

COPY desktop/backend/requirements.txt /app/backend/requirements.txt
# PIP_CERT: optional CA bundle path for builds behind a TLS-intercepting
# proxy (mount the CA into the build and pass --build-arg PIP_CERT=/path).
ARG PIP_CERT=""
RUN if [ -n "$PIP_CERT" ]; then \
        pip install --no-cache-dir --cert "$PIP_CERT" -r /app/backend/requirements.txt; \
    else \
        pip install --no-cache-dir -r /app/backend/requirements.txt; \
    fi

COPY desktop/backend/app /app/backend/app
COPY --from=web-build /build/web/dist /app/web/dist
COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh

RUN useradd --uid 10001 --create-home --shell /usr/sbin/nologin app \
    && mkdir -p /data \
    && chown -R app:app /app /data \
    && chmod 755 /usr/local/bin/docker-entrypoint.sh \
    && CACERT="$(python -c 'import certifi; print(certifi.where())')" \
    && chown app:app "$CACERT" && chmod 664 "$CACERT"
USER app

ENTRYPOINT ["docker-entrypoint.sh"]

VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=3)" || exit 1

CMD ["python", "-m", "app"]

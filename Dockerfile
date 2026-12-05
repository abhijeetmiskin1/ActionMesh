FROM python:3.12-slim

WORKDIR /app

COPY pyproject.toml README.md uv.lock ./
COPY actionmesh ./actionmesh

# Install what the lock resolved, so the image ships the same versions the
# packaged app and the test run used rather than whatever the ranges resolve to
# on build day. `uv` is pinned here so the lock reading itself is reproducible;
# the fallback keeps the image buildable if the lock is ever absent.
RUN if [ -f uv.lock ]; then \
      pip install --no-cache-dir "uv==0.13.10" && \
      uv export --frozen --no-dev --extra server --no-emit-project \
        --format requirements.txt -o /tmp/requirements.txt && \
      pip install --no-cache-dir --only-binary :all: -r /tmp/requirements.txt && \
      pip install --no-cache-dir --no-deps -e .; \
    else \
      pip install --no-cache-dir ".[server]"; \
    fi

ENV ACTIONMESH_HOST=0.0.0.0
ENV ACTIONMESH_PORT=8080
# The image binds off-loopback, so a key is required: config validation refuses to
# start a keyless public bind in every mode. Pass one at run time with
# `docker run -e ACTIONMESH_API_KEY=...`; unset, the container exits at startup
# with a ConfigError instead of serving an unauthenticated control plane.
ENV ACTIONMESH_ENV=development

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"

CMD ["uvicorn", "actionmesh.api:app", "--host", "0.0.0.0", "--port", "8080"]

# Frame sampler service (out-of-process frame extraction for the main pipeline).
#
# BUILD CONTEXT: repo root (todo 61 — the shared frame_sampling_contract
# package under packages/ must be COPYable). Build from the repo root with
# `docker build -f sampler/Dockerfile .`; docker-compose.yml wires the same
# via build.context: . + build.dockerfile: sampler/Dockerfile. The COPY paths
# below are repo-root relative, so `docker build ./sampler` no longer works.
FROM python:3.10-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

ARG USE_CN_MIRROR=true

WORKDIR /app

# Shared contract package import path (COPYed below); todo 62 makes app.main
# import frame_sampling_contract from here.
ENV PYTHONPATH=/app/packages

# ffmpeg: frame extraction (todo 19); curl: container HEALTHCHECK.
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
      sed -i "s/deb.debian.org/mirrors.aliyun.com/g" /etc/apt/sources.list.d/debian.sources; \
    fi && \
    apt-get update && apt-get install -y --no-install-recommends \
      ffmpeg \
      curl \
      && rm -rf /var/lib/apt/lists/*

COPY sampler/pyproject.toml sampler/README.md /app/
COPY sampler/app /app/app
COPY packages /app/packages

# The dev extra pulls in pytest + httpx (TestClient) so the image can run
# its own test suite (see README "Running the tests").
RUN if [ "$USE_CN_MIRROR" = "true" ]; then \
      pip install --no-cache-dir -i https://mirrors.aliyun.com/pypi/simple/ ".[dev]"; \
    else \
      pip install --no-cache-dir ".[dev]"; \
    fi

EXPOSE 18080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -fsS http://127.0.0.1:18080/healthz || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "18080"]

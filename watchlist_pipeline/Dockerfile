# Container for the daily watchlist pipeline (Cloud Run Job, or any Docker host).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 TZ=Asia/Kolkata \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    WATCHLIST_STORAGE_MODE=gcs \
    WATCHLIST_DATA_ROOT=/work

WORKDIR /app
COPY requirements.txt .
# libatomic1: Playwright's bundled Node needs it just to start, before `--with-deps` can install the
# browser's own libraries; the slim image doesn't ship it ("libatomic.so.1: cannot open shared object file").
RUN apt-get update \
 && apt-get install -y --no-install-recommends libatomic1 \
 && pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY . .

# Cloud Run Job: each execution starts with an empty /work; the bucket is the source of truth.
ENTRYPOINT ["python", "run_pipeline.py"]

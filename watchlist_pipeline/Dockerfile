# Container for the daily watchlist pipeline (Cloud Run Job, or any Docker host).
FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 PYTHONUTF8=1 TZ=Asia/Kolkata \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    WATCHLIST_STORAGE_MODE=gcs \
    WATCHLIST_DATA_ROOT=/work

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
 && python -m playwright install --with-deps chromium \
 && rm -rf /var/lib/apt/lists/*

COPY . .

# Cloud Run Job: each execution starts with an empty /work; the bucket is the source of truth.
ENTRYPOINT ["python", "run_pipeline.py"]

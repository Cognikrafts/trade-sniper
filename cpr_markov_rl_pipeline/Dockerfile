# The CPR morning run on the VM (deploy/vm/docker-compose.cpr.yml). By hand, from the repo root:
#   docker build -t cpr --build-context watchlist=watchlist_pipeline cpr_markov_rl_pipeline
# No browser inside: www.nseindia.com refuses cloud machines, and every other source works without one.
FROM python:3.13-slim

ENV TZ=Asia/Kolkata PYTHONUNBUFFERED=1 PYTHONUTF8=1 CPR_BROWSER=0

WORKDIR /work/cpr_markov_rl_pipeline
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# shared with the watchlist: the holiday calendar, the bucket code and the bhavcopy download
COPY --from=watchlist pipeline/ /work/watchlist_pipeline/pipeline/
COPY --from=watchlist steps/bhavcopy_downloader.py /work/watchlist_pipeline/steps/
COPY . .

ENTRYPOINT ["python", "steps/morning_run.py", "--no-wait"]

# deploy_cloud_run.ps1 - build the image and create/update a Cloud Run Job + a daily Cloud Scheduler trigger.
# Run from the watchlist_pipeline/ folder:   .\deploy\deploy_cloud_run.ps1 -Project my-proj -Bucket my-bucket
# Prerequisites (once): gcloud auth login; billing enabled; the two secrets created (see deploy/README.md).
param(
    [Parameter(Mandatory = $true)] [string] $Project,
    [Parameter(Mandatory = $true)] [string] $Bucket,
    [string] $Region = "asia-south1",
    [string] $Job = "watchlist-pipeline",
    [string] $Prefix = "",
    # 19:00 IST every day. The pipeline itself skips weekends/holidays from the holiday files and still runs
    # special weekend sessions (type=trading rows), so the trigger stays "every day".
    [string] $Schedule = "0 19 * * *",
    [string] $ServiceAccountName = "watchlist-pipeline"
)
$ErrorActionPreference = "Stop"
$sa = "$ServiceAccountName@$Project.iam.gserviceaccount.com"
$repo = "$Region-docker.pkg.dev/$Project/watchlist"
$image = "$repo/pipeline:latest"

gcloud config set project $Project
gcloud services enable run.googleapis.com cloudscheduler.googleapis.com artifactregistry.googleapis.com `
    cloudbuild.googleapis.com secretmanager.googleapis.com

# --- service account with access to the bucket and the secrets
if (-not (gcloud iam service-accounts list --filter="email:$sa" --format="value(email)")) {
    gcloud iam service-accounts create $ServiceAccountName --display-name "Watchlist pipeline"
}
gcloud storage buckets add-iam-policy-binding "gs://$Bucket" --member "serviceAccount:$sa" --role roles/storage.objectAdmin
foreach ($s in @("TAPETIDE_TOKEN", "NEWSAPI_KEY")) {
    gcloud secrets add-iam-policy-binding $s --member "serviceAccount:$sa" --role roles/secretmanager.secretAccessor
}

# --- image
if (-not (gcloud artifacts repositories list --location $Region --filter="name~watchlist$" --format="value(name)")) {
    gcloud artifacts repositories create watchlist --repository-format docker --location $Region
}
gcloud builds submit --tag $image .

# --- job (8h timeout covers the one-time 3-year bhavcopy backfill on the first run)
$common = @(
    "--image", $image, "--region", $Region, "--service-account", $sa,
    "--cpu", "2", "--memory", "4Gi", "--task-timeout", "8h", "--max-retries", "0",
    "--set-env-vars", "WATCHLIST_GCS_BUCKET=$Bucket,WATCHLIST_GCS_PREFIX=$Prefix,WATCHLIST_STORAGE_MODE=gcs",
    "--set-secrets", "TAPETIDE_TOKEN=TAPETIDE_TOKEN:latest,NEWSAPI_KEY=NEWSAPI_KEY:latest"
)
if (gcloud run jobs list --region $Region --filter="metadata.name=$Job" --format="value(metadata.name)") {
    gcloud run jobs update $Job @common
} else {
    gcloud run jobs create $Job @common
}

# --- daily trigger
gcloud projects add-iam-policy-binding $Project --member "serviceAccount:$sa" --role roles/run.invoker | Out-Null
$uri = "https://run.googleapis.com/v2/projects/$Project/locations/$Region/jobs/${Job}:run"
$sched = "$Job-daily"
$schedArgs = @("--location", $Region, "--schedule", $Schedule, "--time-zone", "Asia/Kolkata",
    "--uri", $uri, "--http-method", "POST", "--oauth-service-account-email", $sa)
if (gcloud scheduler jobs list --location $Region --filter="name~$sched" --format="value(name)") {
    gcloud scheduler jobs update http $sched @schedArgs
} else {
    gcloud scheduler jobs create http $sched @schedArgs
}
Write-Host "Done. Run once now with:  gcloud run jobs execute $Job --region $Region"

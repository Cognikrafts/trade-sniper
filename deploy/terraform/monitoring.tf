# ------------------------------------------------------------------ off-VM monitor
# The VM reports on itself in Telegram (VM up, pipeline, pre-market READY, watchdog, day-end, VM stopping).
# This part covers what the VM cannot say: it did not start, went silent, or did not stop.
#   Cloud Function <name>-monitor (gen2, Python) + 3 Cloud Scheduler jobs (the free tier is 3 per billing account):
#     morning 07:20 Mon-Fri · ready 09:25 Mon-Fri · evening 18:00 daily (Fridays: weekly cost + holiday-file check)
#   Optional: a budget used only as a cost feed (Pub/Sub) for the weekly cost message (billing_account_id).
# Telegram uses the tradelog bot: the function reads TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID from the
# tradelog-env secret at run time, so no token is stored in Terraform state.

locals {
  monitor     = var.monitor_enabled ? 1 : 0
  billing     = var.monitor_enabled && var.billing_account_id != "" ? 1 : 0
  monitor_dir = "${local.repo_dir}/deploy/monitor"
}

resource "google_project_service" "monitor" {
  for_each = toset(var.monitor_enabled ? concat(
    ["cloudfunctions.googleapis.com", "run.googleapis.com", "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com", "cloudscheduler.googleapis.com"],
    var.billing_account_id != "" ? ["pubsub.googleapis.com", "billingbudgets.googleapis.com"] : []
  ) : [])
  service            = each.value
  disable_on_destroy = false
}

# -- identities: function runtime, function build, scheduler caller
resource "google_service_account" "monitor" {
  count        = local.monitor
  account_id   = "${var.name}-monitor"
  display_name = "Paper-trading VM monitor (function)"
}

resource "google_service_account" "monitor_build" {
  count        = local.monitor
  account_id   = "${var.name}-monitor-build"
  display_name = "Paper-trading VM monitor (build)"
}

resource "google_service_account" "monitor_scheduler" {
  count        = local.monitor
  account_id   = "${var.name}-monitor-sched"
  display_name = "Paper-trading VM monitor (scheduler)"
}

# function: read the VM's status, the tradelog-env secret (Telegram) and the data bucket (status/, holidays)
resource "google_project_iam_member" "monitor_compute" {
  count   = local.monitor
  project = var.project_id
  role    = "roles/compute.viewer"
  member  = "serviceAccount:${google_service_account.monitor[0].email}"
}

resource "google_secret_manager_secret_iam_member" "monitor_tg" {
  count     = local.monitor
  secret_id = google_secret_manager_secret.s["tradelog-env"].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.monitor[0].email}"
}

resource "google_storage_bucket_iam_member" "monitor_data" {
  count  = local.monitor
  bucket = google_storage_bucket.data.name
  role   = "roles/storage.objectViewer"
  member = "serviceAccount:${google_service_account.monitor[0].email}"
}

resource "google_project_iam_member" "monitor_build" {
  for_each = toset(var.monitor_enabled ? ["roles/logging.logWriter", "roles/artifactregistry.writer", "roles/storage.objectViewer"] : [])
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${google_service_account.monitor_build[0].email}"
}

# -- function source (in the deploy bucket) and the function
data "archive_file" "monitor" {
  type        = "zip"
  source_dir  = local.monitor_dir
  output_path = "${path.module}/.build/monitor.zip"
  excludes    = ["__pycache__", "**/__pycache__/**", "**/*.pyc"]
}

resource "google_storage_bucket_object" "monitor" {
  count  = local.monitor
  bucket = google_storage_bucket.deploy.name
  name   = "monitor-${data.archive_file.monitor.output_md5}.zip"
  source = data.archive_file.monitor.output_path
}

resource "google_cloudfunctions2_function" "monitor" {
  count    = local.monitor
  name     = "${var.name}-monitor"
  location = var.region

  build_config {
    runtime         = "python312"
    entry_point     = "handler"
    service_account = google_service_account.monitor_build[0].id
    source {
      storage_source {
        bucket = google_storage_bucket.deploy.name
        object = google_storage_bucket_object.monitor[0].name
      }
    }
  }

  service_config {
    available_memory               = "256M"
    timeout_seconds                = 120
    max_instance_count             = 1
    min_instance_count             = 0
    ingress_settings               = "ALLOW_ALL" # callers still need run.invoker (OIDC from the scheduler)
    all_traffic_on_latest_revision = true
    service_account_email          = google_service_account.monitor[0].email
    environment_variables = {
      PROJECT_ID      = var.project_id
      ZONE            = var.zone
      INSTANCE        = google_compute_instance.vm.name
      TIMEZONE        = var.timezone
      DATA_BUCKET     = google_storage_bucket.data.name
      TELEGRAM_SECRET = "tradelog-env"
      CONFIRM_SUCCESS = tostring(var.monitor_confirm_success)
      BUDGET_SUB      = local.billing == 1 ? google_pubsub_subscription.budget[0].id : ""
      BUDGET_AMOUNT   = tostring(var.budget_amount)
      BUDGET_CURRENCY = var.budget_currency
      BILLING_WEEKDAY = "Fri"
    }
  }

  depends_on = [
    google_project_service.monitor,
    google_project_iam_member.monitor_build,
    google_project_iam_member.monitor_compute,
    google_secret_manager_secret_iam_member.monitor_tg,
    google_storage_bucket_iam_member.monitor_data,
  ]
}

resource "google_cloud_run_service_iam_member" "monitor_invoker" {
  count    = local.monitor
  location = var.region
  service  = google_cloudfunctions2_function.monitor[0].name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.monitor_scheduler[0].email}"
}

# -- the three checks
resource "google_cloud_scheduler_job" "monitor" {
  for_each = var.monitor_enabled ? {
    morning = { cron = var.monitor_morning_cron, what = "VM running and its boot report written (trading days); off on holidays" }
    ready   = { cron = var.monitor_ready_cron, what = "VM sent its pre-market report" }
    evening = { cron = var.monitor_evening_cron, what = "VM stopped; Fridays: weekly cost + holiday files" }
  } : {}
  name        = "${var.name}-monitor-${each.key}"
  region      = var.region
  description = each.value.what
  schedule    = each.value.cron
  time_zone   = var.timezone

  retry_config {
    retry_count = 0 # a retry would repeat the Telegram message
  }

  http_target {
    http_method = "POST"
    uri         = google_cloudfunctions2_function.monitor[0].service_config[0].uri
    body        = base64encode(jsonencode({ action = each.key }))
    headers     = { "Content-Type" = "application/json" }
    oidc_token {
      service_account_email = google_service_account.monitor_scheduler[0].email
      audience              = google_cloudfunctions2_function.monitor[0].service_config[0].uri
    }
  }

  depends_on = [google_cloud_run_service_iam_member.monitor_invoker]
}

# -- optional cost feed: a budget with no e-mail thresholds that publishes the month-to-date cost to Pub/Sub
resource "google_pubsub_topic" "budget" {
  count                      = local.billing
  name                       = "${var.name}-budget"
  message_retention_duration = "604800s"
  depends_on                 = [google_project_service.monitor]
}

resource "google_pubsub_topic_iam_member" "budget_publisher" {
  count  = local.billing
  topic  = google_pubsub_topic.budget[0].id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:billing-budget-alert@system.gserviceaccount.com"
}

resource "google_pubsub_subscription" "budget" {
  count                      = local.billing
  name                       = "${var.name}-budget-pull"
  topic                      = google_pubsub_topic.budget[0].id
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  expiration_policy {
    ttl = "" # never expires
  }
}

resource "google_pubsub_subscription_iam_member" "monitor_budget" {
  count        = local.billing
  subscription = google_pubsub_subscription.budget[0].id
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.monitor[0].email}"
}

resource "google_billing_budget" "feed" {
  count           = local.billing
  billing_account = var.billing_account_id
  display_name    = "${var.name}-cost-feed"

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }
  amount {
    specified_amount {
      currency_code = var.budget_currency
      units         = tostring(floor(var.budget_amount))
    }
  }
  # Alert e-mails at 50/90/100% of the amount go to the billing account's admins.
  threshold_rules {
    threshold_percent = 0.5
  }
  threshold_rules {
    threshold_percent = 0.9
  }
  threshold_rules {
    threshold_percent = 1.0
  }
  all_updates_rule {
    pubsub_topic   = google_pubsub_topic.budget[0].id
    schema_version = "1.0"
  }
  depends_on = [google_pubsub_topic_iam_member.budget_publisher, google_project_service.monitor]
}

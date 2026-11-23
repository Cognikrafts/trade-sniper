###############################################################################
# Monitoring & notifications
#
#   * Secret Manager: Telegram bot token, OpenAlgo API key, GitHub deploy key (values added by
#     you with gcloud - never stored in tfvars or Terraform state)
#   * Budget used purely as a cost DATA FEED -> Pub/Sub (no thresholds, no emails)
#   * One Cloud Function (gen2):
#       morning_check - 09:10 Mon-Fri: alert if VM not RUNNING;
#                       on NSE holidays confirm the holiday shutdown
#       evening_check - 17:40 Mon-Fri: "VM stopped successfully" or alert;
#                       on Fridays also a separate weekly billing message
#   * Two Cloud Scheduler jobs (within the 3 free jobs per billing account)
#   * Telegram bot (second function, same source, entry point "webhook"):
#       /start /start force /stop /autostop /status. Commands that need the
#       order book go to the VM agent through the Pub/Sub topic "<prefix>-vm-cmd".
###############################################################################

resource "google_project_service" "monitoring" {
  for_each = toset(concat(
    [
      "cloudfunctions.googleapis.com",
      "run.googleapis.com",
      "cloudbuild.googleapis.com",
      "artifactregistry.googleapis.com",
      "cloudscheduler.googleapis.com",
      "pubsub.googleapis.com",
      "storage.googleapis.com",
    ],
    var.billing_enabled ? ["billingbudgets.googleapis.com", "cloudbilling.googleapis.com"] : []
  ))

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# -----------------------------------------------------------------------------
# Secrets (containers only - add values with `gcloud secrets versions add`)
# -----------------------------------------------------------------------------
resource "google_secret_manager_secret" "telegram_bot_token" {
  secret_id = "${local.name}-telegram-bot-token"
  labels    = local.labels

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.core]
}

resource "google_secret_manager_secret" "openalgo_api_key" {
  secret_id = "${local.name}-openalgo-api-key"
  labels    = local.labels

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.core]
}

# Read-only GitHub deploy key (private SSH key) for the private trade_sniper repo.
resource "google_secret_manager_secret" "github_deploy_key" {
  secret_id = "${local.name}-github-deploy-key"
  labels    = local.labels

  replication {
    user_managed {
      replicas {
        location = var.region
      }
    }
  }

  depends_on = [google_project_service.core]
}

resource "google_secret_manager_secret_iam_member" "vm_deploy_key" {
  secret_id = google_secret_manager_secret.github_deploy_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.vm.email}"
}

resource "google_secret_manager_secret_iam_member" "vm_telegram" {
  secret_id = google_secret_manager_secret.telegram_bot_token.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.vm.email}"
}

resource "google_secret_manager_secret_iam_member" "vm_openalgo" {
  secret_id = google_secret_manager_secret.openalgo_api_key.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.vm.email}"
}

resource "google_secret_manager_secret_iam_member" "fn_telegram" {
  secret_id = google_secret_manager_secret.telegram_bot_token.id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.fn.email}"
}

# -----------------------------------------------------------------------------
# Budget -> Pub/Sub (cost data feed only)
# -----------------------------------------------------------------------------
resource "google_pubsub_topic" "budget" {
  count                      = var.billing_enabled ? 1 : 0
  name                       = "${local.name}-billing-budget"
  labels                     = local.labels
  message_retention_duration = "604800s"
  depends_on                 = [google_project_service.monitoring]
}

# Google's budget notification identity must be allowed to publish.
resource "google_pubsub_topic_iam_member" "budget_publisher" {
  count  = var.billing_enabled ? 1 : 0
  topic  = google_pubsub_topic.budget[0].id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:billing-budget-alert@system.gserviceaccount.com"
}

# Pull subscription read by the weekly function run (keeps 7 days of messages).
resource "google_pubsub_subscription" "budget" {
  count                      = var.billing_enabled ? 1 : 0
  name                       = "${local.name}-billing-budget-pull"
  topic                      = google_pubsub_topic.budget[0].id
  labels                     = local.labels
  ack_deadline_seconds       = 60
  message_retention_duration = "604800s"
  retain_acked_messages      = false

  expiration_policy {
    ttl = "" # never expire
  }
}

resource "google_billing_budget" "feed" {
  count           = var.billing_enabled ? 1 : 0
  billing_account = var.billing_account_id
  display_name    = "${local.name}-cost-feed"

  budget_filter {
    projects = ["projects/${data.google_project.this.number}"]
  }

  amount {
    specified_amount {
      currency_code = var.budget_currency
      units         = tostring(floor(var.budget_reference_amount))
    }
  }

  # No threshold_rules: nothing is emailed. Pub/Sub still receives the current
  # month-to-date cost several times a day.
  all_updates_rule {
    pubsub_topic                     = google_pubsub_topic.budget[0].id
    schema_version                   = "1.0"
    disable_default_iam_recipients   = true
    monitoring_notification_channels = []
  }

  depends_on = [google_pubsub_topic_iam_member.budget_publisher, google_project_service.monitoring]

  lifecycle {
    precondition {
      condition     = var.billing_account_id != ""
      error_message = "billing_account_id is required when billing_enabled = true."
    }
  }
}

# -----------------------------------------------------------------------------
# Telegram commands -> VM agent (short-lived: an unread /stop must not run at
# the next boot; the agent also ignores messages older than 3 minutes)
# -----------------------------------------------------------------------------
resource "google_pubsub_topic" "vm_cmd" {
  name                       = "${local.name}-vm-cmd"
  labels                     = local.labels
  message_retention_duration = "600s"
  depends_on                 = [google_project_service.monitoring]
}

resource "google_pubsub_subscription" "vm_cmd" {
  name                       = "${local.name}-vm-cmd-pull"
  topic                      = google_pubsub_topic.vm_cmd.id
  labels                     = local.labels
  ack_deadline_seconds       = 30
  message_retention_duration = "600s"
  retain_acked_messages      = false

  expiration_policy {
    ttl = "" # never expire
  }
}

resource "google_pubsub_topic_iam_member" "bot_publisher" {
  topic  = google_pubsub_topic.vm_cmd.id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${google_service_account.fn.email}"
}

resource "google_pubsub_subscription_iam_member" "vm_cmd_subscriber" {
  subscription = google_pubsub_subscription.vm_cmd.id
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.vm.email}"
}

# -----------------------------------------------------------------------------
# Service accounts: function runtime, function build, scheduler caller
# -----------------------------------------------------------------------------
resource "google_service_account" "fn" {
  account_id   = "${local.name}-fn"
  display_name = "trade-sniper monitor function"
  depends_on   = [google_project_service.core]
}

resource "google_service_account" "build" {
  account_id   = "${local.name}-build"
  display_name = "trade-sniper function build"
  depends_on   = [google_project_service.core]
}

resource "google_service_account" "scheduler" {
  account_id   = "${local.name}-sched"
  display_name = "trade-sniper scheduler invoker"
  depends_on   = [google_project_service.core]
}

# Function: read VM status.
resource "google_project_iam_member" "fn_compute_viewer" {
  project = var.project_id
  role    = "roles/compute.viewer"
  member  = "serviceAccount:${google_service_account.fn.email}"
}

resource "google_pubsub_subscription_iam_member" "fn_subscriber" {
  count        = var.billing_enabled ? 1 : 0
  subscription = google_pubsub_subscription.budget[0].id
  role         = "roles/pubsub.subscriber"
  member       = "serviceAccount:${google_service_account.fn.email}"
}

resource "google_project_iam_member" "build_roles" {
  for_each = toset([
    "roles/logging.logWriter",
    "roles/artifactregistry.writer",
    "roles/storage.objectViewer",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.build.email}"
}

# -----------------------------------------------------------------------------
# Function source
# -----------------------------------------------------------------------------
resource "google_storage_bucket" "fn_source" {
  name                        = "${var.project_id}-${local.name}-fn-src"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true
  labels                      = local.labels

  lifecycle_rule {
    condition {
      age = 30
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.monitoring]
}

data "archive_file" "fn" {
  type        = "zip"
  source_dir  = "${path.module}/function"
  output_path = "${path.module}/.build/function.zip"
}

resource "google_storage_bucket_object" "fn" {
  name   = "function-${data.archive_file.fn.output_md5}.zip"
  bucket = google_storage_bucket.fn_source.name
  source = data.archive_file.fn.output_path
}

locals {
  # Shared by both functions (same source zip, different entry points).
  fn_env = {
    PROJECT_ID                = var.project_id
    ZONE                      = var.zone
    INSTANCE                  = google_compute_instance.vm.name
    TIMEZONE                  = var.timezone
    TELEGRAM_CHAT_ID          = var.telegram_chat_id
    TELEGRAM_SECRET           = google_secret_manager_secret.telegram_bot_token.secret_id
    TELEGRAM_ALLOWED_USER_IDS = jsonencode(var.telegram_allowed_user_ids)
    NSE_HOLIDAYS              = jsonencode(var.nse_holidays)
    BUDGET_SUB                = var.billing_enabled ? google_pubsub_subscription.budget[0].id : ""
    BUDGET_AMOUNT             = tostring(var.budget_reference_amount)
    BUDGET_CURRENCY           = var.budget_currency
    BILLING_WEEKDAY           = var.billing_summary_weekday
    CONFIRM_SUCCESS           = tostring(var.confirm_success_messages)
    CMD_TOPIC                 = google_pubsub_topic.vm_cmd.id
    MARKET_OPEN               = var.market_open_time
    MARKET_CLOSE              = var.market_close_time
    START_WINDOW_OPEN         = var.start_window_open
    SCHEDULE_START_TIME       = var.schedule_start_time
    SCHEDULE_STOP_TIME        = var.schedule_stop_time
    AUTOSTOP_WARN_MINUTES     = tostring(var.autostop_warn_minutes)
    FORCE_AUTOSTOP_HOURS      = tostring(var.force_autostop_hours)
    FORCE_MAX_HOURS           = tostring(var.force_max_hours)
    VM_HOURLY_INR             = tostring(var.vm_hourly_inr)
  }
}

resource "google_cloudfunctions2_function" "bot" {
  name     = "${local.name}-bot"
  location = var.region
  labels   = local.labels

  build_config {
    runtime         = "python312"
    entry_point     = "webhook"
    service_account = google_service_account.build.id

    source {
      storage_source {
        bucket = google_storage_bucket.fn_source.name
        object = google_storage_bucket_object.fn.name
      }
    }
  }

  service_config {
    available_memory               = "256M"
    timeout_seconds                = 60
    max_instance_count             = 1
    min_instance_count             = 0 # warm instance would cost ~$5-10/month
    ingress_settings               = "ALLOW_ALL"
    all_traffic_on_latest_revision = true
    service_account_email          = google_service_account.fn.email
    environment_variables          = local.fn_env
  }

  depends_on = [
    google_project_service.monitoring,
    google_project_iam_member.build_roles,
    google_project_iam_member.fn_compute_viewer,
    google_secret_manager_secret_iam_member.fn_telegram,
  ]
}

# Telegram cannot send OIDC tokens, so the bot URL is public. Every request must
# carry the X-Telegram-Bot-Api-Secret-Token header (derived from the bot token)
# and come from TELEGRAM_CHAT_ID; everything else is rejected / ignored.
resource "google_cloud_run_service_iam_member" "bot_public" {
  location = var.region
  service  = google_cloudfunctions2_function.bot.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

resource "google_cloudfunctions2_function" "monitor" {
  name     = "${local.name}-monitor"
  location = var.region
  labels   = local.labels

  build_config {
    runtime         = "python312"
    entry_point     = "handler"
    service_account = google_service_account.build.id

    source {
      storage_source {
        bucket = google_storage_bucket.fn_source.name
        object = google_storage_bucket_object.fn.name
      }
    }
  }

  service_config {
    available_memory               = "256M"
    timeout_seconds                = 60
    max_instance_count             = 1
    min_instance_count             = 0
    ingress_settings               = "ALLOW_ALL" # auth still required (OIDC)
    all_traffic_on_latest_revision = true
    service_account_email          = google_service_account.fn.email

    environment_variables = merge(local.fn_env, {
      BOT_URL = google_cloudfunctions2_function.bot.service_config[0].uri
    })
  }

  depends_on = [
    google_project_service.monitoring,
    google_project_iam_member.build_roles,
    google_project_iam_member.fn_compute_viewer,
    google_secret_manager_secret_iam_member.fn_telegram,
  ]
}

# Only the scheduler's service account may invoke the function.
resource "google_cloud_run_service_iam_member" "scheduler_invoker" {
  location = var.region
  service  = google_cloudfunctions2_function.monitor.name
  role     = "roles/run.invoker"
  member   = "serviceAccount:${google_service_account.scheduler.email}"
}

# -----------------------------------------------------------------------------
# Scheduler jobs
# -----------------------------------------------------------------------------
resource "google_cloud_scheduler_job" "morning_check" {
  name        = "${local.name}-morning-check"
  region      = var.region
  description = "Telegram alert if the trade-sniper VM is not running"
  schedule    = var.morning_check_cron
  time_zone   = var.timezone

  retry_config {
    retry_count = 0 # avoid duplicate Telegram messages
  }

  http_target {
    http_method = "POST"
    uri         = google_cloudfunctions2_function.monitor.service_config[0].uri
    body        = base64encode(jsonencode({ action = "morning_check" }))
    headers     = { "Content-Type" = "application/json" }

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = google_cloudfunctions2_function.monitor.service_config[0].uri
    }
  }

  depends_on = [google_cloud_run_service_iam_member.scheduler_invoker]
}

resource "google_cloud_scheduler_job" "evening_check" {
  name        = "${local.name}-evening-check"
  region      = var.region
  description = "Confirm the VM stopped (+ weekly billing on ${var.billing_summary_weekday})"
  schedule    = var.evening_check_cron
  time_zone   = var.timezone

  retry_config {
    retry_count = 0 # avoid duplicate Telegram messages
  }

  http_target {
    http_method = "POST"
    uri         = google_cloudfunctions2_function.monitor.service_config[0].uri
    body        = base64encode(jsonencode({ action = "evening_check" }))
    headers     = { "Content-Type" = "application/json" }

    oidc_token {
      service_account_email = google_service_account.scheduler.email
      audience              = google_cloudfunctions2_function.monitor.service_config[0].uri
    }
  }

  depends_on = [google_cloud_run_service_iam_member.scheduler_invoker]
}

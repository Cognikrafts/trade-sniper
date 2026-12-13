# ------------------------------------------------------------------ off-VM monitor + control bot
# The VM reports on itself in Telegram (VM up, pipeline, pre-market READY, watchdog, day-end, VM stopping).
# This part covers what the VM cannot say: it did not start, went silent, or did not stop.
#   Cloud Function <name>-monitor (gen2, Python) + 3 Cloud Scheduler jobs (the free tier is 3 per billing account):
#     morning 07:20 Mon-Fri · ready 09:25 Mon-Fri · evening 18:00 daily (Fridays: weekly cost + holiday-file check)
#   Optional: a budget used only as a cost feed (Pub/Sub) for the weekly cost message (billing_account_id).
# Telegram uses the tradelog bot: the function reads TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID from the
# tradelog-env secret at run time, so no token is stored in Terraform state.
#
# Control bot (ported from infra/): Cloud Function <name>-bot, a Telegram webhook for /start, /start force,
# /stop, /autostop, /status. It needs its OWN bot (secret control-bot-token): tradelog's bot polls on the VM,
# and Telegram allows either polling or a webhook per bot. It starts the VM and writes metadata keys (auto-stop,
# maintenance session); commands for the running VM go over Pub/Sub (<name>-vm-cmd) to the VM agent
# (deploy/vm/agent/agent.py), which checks paper plans before stopping and enforces the auto-stops.

locals {
  monitor     = var.monitor_enabled ? 1 : 0
  billing     = var.monitor_enabled && var.billing_account_id != "" ? 1 : 0
  monitor_dir = "${local.repo_dir}/deploy/monitor"
  # function zip = deploy/monitor/* + the shared rules.py from the VM agent (one copy for both)
  monitor_files = {
    for f in fileset(local.monitor_dir, "*.{py,txt}") : f => "${local.monitor_dir}/${f}"
  }
  monitor_env = {
    PROJECT_ID         = var.project_id
    ZONE               = var.zone
    INSTANCE           = google_compute_instance.vm.name
    TIMEZONE           = var.timezone
    DATA_BUCKET        = google_storage_bucket.data.name
    TELEGRAM_SECRET    = "tradelog-env"
    CONTROL_BOT_SECRET = "control-bot-token"
    CONFIRM_SUCCESS    = tostring(var.monitor_confirm_success)
    # IDs written out (not resource references) so the map is known at plan time. With a reference to a
    # resource created in the same apply, the google provider fails with "inconsistent final plan".
    BUDGET_SUB            = local.billing == 1 ? "projects/${var.project_id}/subscriptions/${var.name}-budget-pull" : ""
    BUDGET_AMOUNT         = tostring(var.budget_amount)
    BUDGET_CURRENCY       = var.budget_currency
    BILLING_WEEKDAY       = "Fri"
    CMD_TOPIC             = local.monitor == 1 ? "projects/${var.project_id}/topics/${var.name}-vm-cmd" : ""
    START_WINDOW_OPEN     = var.start_window_open
    SCHEDULE_START_TIME   = local.schedule_start
    SCHEDULE_STOP_TIME    = local.fallback_stop_time
    AUTOSTOP_WARN_MINUTES = tostring(var.autostop_warn_minutes)
    FORCE_AUTOSTOP_HOURS  = tostring(var.force_autostop_hours)
    FORCE_MAX_HOURS       = tostring(var.force_max_hours)
    VM_HOURLY_INR         = tostring(var.vm_hourly_inr)
  }
}

resource "google_project_service" "monitor" {
  for_each = toset(var.monitor_enabled ? concat(
    ["cloudfunctions.googleapis.com", "run.googleapis.com", "cloudbuild.googleapis.com",
    "artifactregistry.googleapis.com", "cloudscheduler.googleapis.com", "pubsub.googleapis.com"],
    var.billing_account_id != "" ? ["billingbudgets.googleapis.com"] : []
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
  for_each  = toset(var.monitor_enabled ? ["tradelog-env", "control-bot-token"] : [])
  secret_id = google_secret_manager_secret.s[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = "serviceAccount:${google_service_account.monitor[0].email}"
}

# The bot starts the VM and writes its run-time metadata; the VM agent writes metadata (stop reason).
# Scoped to THIS instance. start/setMetadata on a VM with a service account also need actAs on it.
resource "google_compute_instance_iam_member" "control" {
  for_each = var.monitor_enabled ? {
    vm  = local.sa_member
    bot = "serviceAccount:${google_service_account.monitor[0].email}"
  } : {}
  zone          = var.zone
  instance_name = google_compute_instance.vm.name
  role          = "roles/compute.instanceAdmin.v1"
  member        = each.value
}

resource "google_service_account_iam_member" "control_act_as" {
  for_each = var.monitor_enabled ? {
    vm  = local.sa_member
    bot = "serviceAccount:${google_service_account.monitor[0].email}"
  } : {}
  service_account_id = google_service_account.vm.name
  role               = "roles/iam.serviceAccountUser"
  member             = each.value
}

# Bot -> VM agent commands. Short retention: a /stop sent while the VM is off must not run at the next boot
# (the agent also ignores commands older than 3 minutes).
resource "google_pubsub_topic" "vm_cmd" {
  count                      = local.monitor
  name                       = "${var.name}-vm-cmd"
  message_retention_duration = "600s"
  depends_on                 = [google_project_service.monitor]
}

resource "google_pubsub_subscription" "vm_cmd" {
  count                      = local.monitor
  name                       = "${var.name}-vm-cmd-pull"
  topic                      = google_pubsub_topic.vm_cmd[0].id
  ack_deadline_seconds       = 30
  message_retention_duration = "600s"
  expiration_policy {
    ttl = "" # never expires
  }
}

resource "google_pubsub_topic_iam_member" "bot_publisher" {
  count  = local.monitor
  topic  = google_pubsub_topic.vm_cmd[0].id
  role   = "roles/pubsub.publisher"
  member = "serviceAccount:${google_service_account.monitor[0].email}"
}

resource "google_pubsub_subscription_iam_member" "vm_cmd_subscriber" {
  count        = local.monitor
  subscription = google_pubsub_subscription.vm_cmd[0].id
  role         = "roles/pubsub.subscriber"
  member       = local.sa_member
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
  output_path = "${path.module}/.build/monitor.zip"
  dynamic "source" {
    for_each = local.monitor_files
    content {
      filename = source.key
      content  = file(source.value)
    }
  }
  source {
    filename = "rules.py"
    content  = file("${local.vm_dir}/agent/rules.py")
  }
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
    environment_variables          = merge(local.monitor_env, { BOT_URL = google_cloudfunctions2_function.bot[0].service_config[0].uri })
  }

  depends_on = [
    google_project_service.monitor,
    google_project_iam_member.monitor_build,
    google_project_iam_member.monitor_compute,
    google_secret_manager_secret_iam_member.monitor_tg,
    google_storage_bucket_iam_member.monitor_data,
    google_pubsub_topic.vm_cmd, # named in CMD_TOPIC / BUDGET_SUB (as text, see local.monitor_env)
    google_pubsub_subscription.budget,
  ]
}

# Control bot: same zip, entry point "webhook". Telegram can't send OIDC tokens, so the URL is public;
# every request must carry the X-Telegram-Bot-Api-Secret-Token derived from the bot token and come from
# the owner's chat, everything else is rejected or ignored.
resource "google_cloudfunctions2_function" "bot" {
  count    = local.monitor
  name     = "${var.name}-bot"
  location = var.region

  build_config {
    runtime         = "python312"
    entry_point     = "webhook"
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
    timeout_seconds                = 60
    max_instance_count             = 1
    min_instance_count             = 0 # a warm instance would cost a few $ a month; cold start ~2-4 s
    ingress_settings               = "ALLOW_ALL"
    all_traffic_on_latest_revision = true
    service_account_email          = google_service_account.monitor[0].email
    environment_variables          = local.monitor_env
  }

  depends_on = [
    google_project_service.monitor,
    google_project_iam_member.monitor_build,
    google_secret_manager_secret_iam_member.monitor_tg,
    google_pubsub_topic.vm_cmd,
  ]
}

resource "google_cloud_run_service_iam_member" "bot_public" {
  count    = local.monitor
  location = var.region
  service  = google_cloudfunctions2_function.bot[0].name
  role     = "roles/run.invoker"
  member   = "allUsers"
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

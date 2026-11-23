###############################################################################
# trade-sniper on GCP - core infrastructure (one VM runs everything)
#
#   * Dedicated VPC + subnet in Mumbai
#   * Static external IPv4 (register this with Zerodha Kite) - kept attached
#     to the VM permanently, billed at the "in use" rate even while stopped
#   * Firewall: SSH only through IAP. Nothing else is reachable from outside.
#   * e2-medium Ubuntu 24.04 VM, pd-standard disk, Shielded VM, OS Login
#       - openalgo.service        (OpenAlgo, 127.0.0.1:5000/8765/5555)
#       - openalgo-agent.service  (Telegram agent, login reminder, summary)
#       - nse-data-*.timer        (results pipeline tick + daily reference data)
#       - agent_trader.service    (installed, disabled until the agents exist)
#   * Start/stop schedule (Mon-Fri, IST, 08:00-17:30)
#   * Daily boot-disk snapshots
#   * Telegram control (see monitoring.tf): VM/bot may start/stop THIS VM only
#   * Watchlist bucket + Vertex AI access: see storage.tf
###############################################################################

terraform {
  required_version = ">= 1.5.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = ">= 6.0, < 8.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = ">= 2.4"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone

  # Needed so the Billing Budgets API (called with your user credentials)
  # bills its quota to this project instead of failing.
  user_project_override = true
  billing_project       = var.project_id
}

data "google_project" "this" {
  project_id = var.project_id
}

locals {
  name   = var.name_prefix
  labels = merge(var.labels, { app = "trade-sniper", managed-by = "terraform" })

  watchlist_bucket = var.watchlist_bucket_name != "" ? var.watchlist_bucket_name : "${var.name_prefix}-watchlist"

  # Google's IAP TCP-forwarding range (fixed, documented by Google).
  iap_range = "35.235.240.0/20"

  compute_service_agent = "serviceAccount:service-${data.google_project.this.number}@compute-system.iam.gserviceaccount.com"

  # Non-secret runtime config handed to the VM through instance metadata.
  # Read at every boot, so `terraform apply` updates it in place (no rebuild).
  vm_config = {
    project_id             = var.project_id
    timezone               = var.timezone
    telegram_chat_id       = var.telegram_chat_id
    telegram_secret        = google_secret_manager_secret.telegram_bot_token.secret_id
    openalgo_api_secret    = google_secret_manager_secret.openalgo_api_key.secret_id
    nse_holidays           = var.nse_holidays
    holiday_window_start   = var.holiday_window_start
    holiday_window_end     = var.holiday_window_end
    trade_summary_time     = var.trade_summary_time
    login_check_times      = var.login_check_times
    schedule_stop_time     = var.schedule_stop_time
    schedule_start_time    = var.schedule_start_time
    market_open_time       = var.market_open_time
    market_close_time      = var.market_close_time
    start_window_open      = var.start_window_open
    autostop_warn_minutes  = var.autostop_warn_minutes
    force_autostop_hours   = var.force_autostop_hours
    force_max_hours        = var.force_max_hours
    cmd_subscription       = google_pubsub_subscription.vm_cmd.id
    zone                   = var.zone
    instance_name          = "${var.name_prefix}-vm"
    openalgo_repo          = var.openalgo_repo
    openalgo_ref           = var.openalgo_ref
    openalgo_valid_brokers = var.openalgo_valid_brokers
    auto_install_openalgo  = var.auto_install_openalgo
    swap_size_gb           = var.swap_size_gb

    # trade_sniper (nse_data + agent_trader) - see install-trade-sniper.sh
    trade_sniper_repo          = var.trade_sniper_repo
    trade_sniper_ref           = var.trade_sniper_ref
    auto_install_trade_sniper  = var.auto_install_trade_sniper
    github_deploy_key_secret   = google_secret_manager_secret.github_deploy_key.secret_id
    nse_data_tick_interval_min = var.nse_data_tick_interval_min
    nse_data_refdata_times     = var.nse_data_refdata_times
    nse_data_memory_max        = var.nse_data_memory_max
    watchlist_bucket           = local.watchlist_bucket
    vertex_ai_enabled          = var.vertex_ai_enabled
    region                     = var.region
  }
}

# -----------------------------------------------------------------------------
# APIs
# -----------------------------------------------------------------------------
resource "google_project_service" "core" {
  for_each = toset([
    "compute.googleapis.com",
    "iam.googleapis.com",
    "cloudresourcemanager.googleapis.com",
    "iap.googleapis.com",
    "oslogin.googleapis.com",
    "secretmanager.googleapis.com",
    "logging.googleapis.com",
  ])

  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

# -----------------------------------------------------------------------------
# Network
# -----------------------------------------------------------------------------
resource "google_compute_network" "vpc" {
  name                    = "${local.name}-vpc"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.core]
}

resource "google_compute_subnetwork" "subnet" {
  name                     = "${local.name}-subnet"
  region                   = var.region
  network                  = google_compute_network.vpc.id
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

# SSH only from Google's IAP range (gcloud compute ssh --tunnel-through-iap)
# plus any optional extra CIDRs you list in tfvars.
resource "google_compute_firewall" "ssh_iap" {
  name          = "${local.name}-allow-ssh-iap"
  network       = google_compute_network.vpc.name
  direction     = "INGRESS"
  priority      = 1000
  source_ranges = concat([local.iap_range], var.extra_ssh_source_ranges)
  target_tags   = ["${local.name}-vm"]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

# Explicit low-priority deny for everything else inbound (documentation value;
# GCP already denies ingress by default).
resource "google_compute_firewall" "deny_all_ingress" {
  name          = "${local.name}-deny-all-ingress"
  network       = google_compute_network.vpc.name
  direction     = "INGRESS"
  priority      = 65000
  source_ranges = ["0.0.0.0/0"]

  deny {
    protocol = "all"
  }
}

# -----------------------------------------------------------------------------
# Static IP - THIS is the address you whitelist in the Kite developer console.
# prevent_destroy: Terraform refuses to release it (Zerodha allows changing the
# registered IP only once a week). See README "Removing everything".
# -----------------------------------------------------------------------------
resource "google_compute_address" "static" {
  name         = "${local.name}-ip"
  region       = var.region
  address_type = "EXTERNAL"
  network_tier = "PREMIUM"
  labels       = local.labels

  lifecycle {
    prevent_destroy = true
  }

  depends_on = [google_project_service.core]
}

# -----------------------------------------------------------------------------
# VM service account (least privilege)
# -----------------------------------------------------------------------------
resource "google_service_account" "vm" {
  account_id   = "${local.name}-vm"
  display_name = "trade-sniper VM"
  depends_on   = [google_project_service.core]
}

resource "google_project_iam_member" "vm_roles" {
  for_each = toset([
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])

  project = var.project_id
  role    = each.value
  member  = "serviceAccount:${google_service_account.vm.email}"
}

# Optional: grant other people/accounts IAP-SSH + OS Login admin on the project.
# Project Owners already have these permissions.
resource "google_project_iam_member" "ssh_users_iap" {
  for_each = toset(var.ssh_members)
  project  = var.project_id
  role     = "roles/iap.tunnelResourceAccessor"
  member   = each.value
}

resource "google_project_iam_member" "ssh_users_oslogin" {
  for_each = toset(var.ssh_members)
  project  = var.project_id
  role     = "roles/compute.osAdminLogin"
  member   = each.value
}

# -----------------------------------------------------------------------------
# Start/stop schedule
# -----------------------------------------------------------------------------
resource "google_compute_resource_policy" "schedule" {
  count  = var.schedule_enabled ? 1 : 0
  name   = "${local.name}-market-hours"
  region = var.region

  instance_schedule_policy {
    vm_start_schedule {
      schedule = var.schedule_start_cron
    }
    vm_stop_schedule {
      schedule = var.schedule_stop_cron
    }
    time_zone = var.timezone
  }
}

# The Compute Engine service agent performs the scheduled start/stop and needs
# permission to do so - without this the schedule silently does nothing.
resource "google_project_iam_member" "compute_agent_scheduler" {
  count   = var.schedule_enabled ? 1 : 0
  project = var.project_id
  role    = "roles/compute.instanceAdmin.v1"
  member  = local.compute_service_agent

  depends_on = [google_project_service.core]
}

# -----------------------------------------------------------------------------
# Daily snapshots of the boot disk (SQLite DBs, .env with encryption keys)
# -----------------------------------------------------------------------------
resource "google_compute_resource_policy" "snapshots" {
  count  = var.snapshot_enabled ? 1 : 0
  name   = "${local.name}-daily-snapshots"
  region = var.region

  snapshot_schedule_policy {
    schedule {
      daily_schedule {
        days_in_cycle = 1
        start_time    = var.snapshot_start_time_utc
      }
    }
    retention_policy {
      max_retention_days    = var.snapshot_retention_days
      on_source_disk_delete = "KEEP_AUTO_SNAPSHOTS"
    }
    snapshot_properties {
      labels            = local.labels
      storage_locations = [var.region]
    }
  }
}

# -----------------------------------------------------------------------------
# The VM
# -----------------------------------------------------------------------------
resource "google_compute_instance" "vm" {
  name         = "${local.name}-vm"
  machine_type = var.machine_type
  zone         = var.zone
  tags         = ["${local.name}-vm"]
  labels       = local.labels

  allow_stopping_for_update = true
  deletion_protection       = var.deletion_protection

  boot_disk {
    auto_delete = true
    initialize_params {
      image  = var.image
      size   = var.boot_disk_size_gb
      type   = var.boot_disk_type
      labels = local.labels
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.subnet.id
    access_config {
      nat_ip       = google_compute_address.static.address
      network_tier = "PREMIUM"
    }
  }

  # Standard (not Spot) VM: Google will not reclaim it in the middle of market hours.
  scheduling {
    provisioning_model  = "STANDARD"
    preemptible         = false
    automatic_restart   = true
    on_host_maintenance = "MIGRATE"
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  service_account {
    email  = google_service_account.vm.email
    scopes = ["cloud-platform"] # actual access is limited by IAM roles above
  }

  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
    startup-script         = file("${path.module}/scripts/startup.sh")
    shutdown-script        = file("${path.module}/scripts/shutdown.sh")
    oa-ops-py              = file("${path.module}/scripts/oa_ops.py")
    oa-rules-py            = file("${path.module}/function/rules.py")
    oa-install-sh          = file("${path.module}/scripts/install-openalgo.sh")
    oa-install-ts-sh       = file("${path.module}/scripts/install-trade-sniper.sh")
    oa-config              = jsonencode(local.vm_config)
  }

  # Runtime keys written by the Telegram bot / VM agent - not managed by Terraform:
  #   oa-autostop, oa-force-stop, oa-start-reason, oa-stop-reason
  lifecycle {
    ignore_changes = [
      metadata["oa-autostop"],
      metadata["oa-force-stop"],
      metadata["oa-start-reason"],
      metadata["oa-stop-reason"],
    ]
  }

  resource_policies = var.schedule_enabled ? [google_compute_resource_policy.schedule[0].id] : []

  depends_on = [
    google_project_iam_member.vm_roles,
    google_project_iam_member.compute_agent_scheduler,
    google_secret_manager_secret_iam_member.vm_telegram,
    google_secret_manager_secret_iam_member.vm_openalgo,
    google_secret_manager_secret_iam_member.vm_deploy_key,
    google_storage_bucket_iam_member.vm_watchlist,
  ]
}

# The VM agent stops its own VM and writes the runtime metadata keys; the bot
# function starts the VM and writes them too. Scoped to THIS instance only.
resource "google_compute_instance_iam_member" "self_admin" {
  for_each = {
    vm  = "serviceAccount:${google_service_account.vm.email}"
    bot = "serviceAccount:${google_service_account.fn.email}"
  }

  project       = var.project_id
  zone          = var.zone
  instance_name = google_compute_instance.vm.name
  role          = "roles/compute.instanceAdmin.v1"
  member        = each.value
}

# setMetadata / start on a VM that runs as a service account also needs actAs on
# that service account (granted on this one service account, not project-wide).
resource "google_service_account_iam_member" "vm_sa_user" {
  for_each = {
    vm  = "serviceAccount:${google_service_account.vm.email}"
    bot = "serviceAccount:${google_service_account.fn.email}"
  }

  service_account_id = google_service_account.vm.name
  role               = "roles/iam.serviceAccountUser"
  member             = each.value
}

resource "google_compute_disk_resource_policy_attachment" "snapshots" {
  count = var.snapshot_enabled ? 1 : 0
  name  = google_compute_resource_policy.snapshots[0].name
  zone  = var.zone
  # The boot disk is created with the instance; its name is the last URL segment.
  disk = reverse(split("/", google_compute_instance.vm.boot_disk[0].source))[0]
}

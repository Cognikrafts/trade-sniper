data "google_project" "this" {}

locals {
  repo_dir     = abspath("${path.module}/../..")
  tradelog_dir = "${local.repo_dir}/tradelog"
  pipeline_dir = "${local.repo_dir}/watchlist_pipeline"
  vm_dir       = "${local.repo_dir}/deploy/vm"
  tags         = [var.name]
  sa_member    = "serviceAccount:${google_service_account.vm.email}"

  data_bucket     = "${var.project_id}-watchlist-data"
  external_bucket = "${var.project_id}-external-calls"

  # "30 17 * * 1-5" -> "17:30": the shutdown message uses it to tell a fallback stop from a manual one.
  stop_parts         = split(" ", var.stop_schedule)
  fallback_stop_time = try(format("%02d:%02d", tonumber(local.stop_parts[1]), tonumber(local.stop_parts[0])), "")

  # The VM's network: its own VPC (default) or an existing one named in var.network.
  network   = var.network == "" ? google_compute_network.vpc[0].id : var.network
  subnet_id = var.network == "" ? google_compute_subnetwork.subnet[0].id : null

  # Values are added by you with gcloud; Terraform only creates the empty secrets.
  secret_ids = ["tradelog-env", "openalgo-env", "watchlist-env", "tailscale-authkey"]
}

# ------------------------------------------------------------------ APIs

resource "google_project_service" "apis" {
  for_each           = toset(["compute.googleapis.com", "secretmanager.googleapis.com", "iap.googleapis.com", "storage.googleapis.com"])
  service            = each.value
  disable_on_destroy = false
}

# ------------------------------------------------------------------ identity

# The VM's own identity: reads the bundles and its secrets, reads/writes the two data buckets, writes logs.
resource "google_service_account" "vm" {
  account_id   = "${var.name}-vm"
  display_name = "Paper-trading VM"
}

resource "google_project_iam_member" "vm_logs" {
  for_each = toset(["roles/logging.logWriter", "roles/monitoring.metricWriter"])
  project  = var.project_id
  role     = each.value
  member   = local.sa_member
}

# Instance schedules are carried out by the Compute Engine service agent,
# which needs permission to start/stop the VM.
resource "google_project_iam_member" "schedule_agent" {
  project    = var.project_id
  role       = "roles/compute.instanceAdmin.v1"
  member     = "serviceAccount:service-${data.google_project.this.number}@compute-system.iam.gserviceaccount.com"
  depends_on = [google_project_service.apis]
}

# ------------------------------------------------------------------ secrets
# Terraform creates the secrets but never their values, so no secret (and not your
# e-mail address) ends up in Terraform state. Add values with gcloud (see README / outputs).

resource "google_secret_manager_secret" "s" {
  for_each  = toset(local.secret_ids)
  secret_id = each.value
  replication {
    auto {}
  }
  depends_on = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "s" {
  for_each  = google_secret_manager_secret.s
  secret_id = each.value.id
  role      = "roles/secretmanager.secretAccessor"
  member    = local.sa_member
}

# ------------------------------------------------------------------ data buckets

# Pipeline storage (market_data/...) plus ledger/<date>/. Versioned; old versions go after 30 days.
resource "google_storage_bucket" "data" {
  name                        = local.data_bucket
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }
  # Day-end copies of the tradelog and OpenAlgo databases: keep 45 days.
  lifecycle_rule {
    condition {
      age            = 45
      matches_prefix = ["backups/"]
    }
    action {
      type = "Delete"
    }
  }
  # Status objects for the off-VM monitor: keep 30 days.
  lifecycle_rule {
    condition {
      age            = 30
      matches_prefix = ["status/"]
    }
    action {
      type = "Delete"
    }
  }
  lifecycle {
    prevent_destroy = true
  }
  depends_on = [google_project_service.apis]
}

# External calls (CSV recommendations). Layout, created by the app as files arrive:
#   inbox/   processed/<date>/   rejected/<date>/
resource "google_storage_bucket" "external" {
  name                        = local.external_bucket
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false

  versioning {
    enabled = true
  }
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
    }
    action {
      type = "Delete"
    }
  }
  depends_on = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "vm_data" {
  bucket = google_storage_bucket.data.name
  role   = "roles/storage.objectAdmin"
  member = local.sa_member
}

resource "google_storage_bucket_iam_member" "vm_external" {
  bucket = google_storage_bucket.external.name
  role   = "roles/storage.objectAdmin"
  member = local.sa_member
}

# ------------------------------------------------------------------ code bundles

resource "google_storage_bucket" "deploy" {
  name                        = "${var.project_id}-${var.name}-deploy"
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = true # holds only the code bundles
  depends_on                  = [google_project_service.apis]
}

resource "google_storage_bucket_iam_member" "vm_read" {
  bucket = google_storage_bucket.deploy.name
  role   = "roles/storage.objectViewer"
  member = local.sa_member
}

# Source only: no data, secrets, virtualenvs, caches or build output.
data "archive_file" "tradelog" {
  type        = "zip"
  source_dir  = local.tradelog_dir
  output_path = "${path.module}/.build/tradelog.zip"
  excludes = [
    ".env",
    "**/.env",
    "data",
    "data/**",
    "deploy",
    "deploy/**",
    ".git",
    ".git/**",
    "**/node_modules",
    "**/node_modules/**",
    "**/dist",
    "**/dist/**",
    ".venv",
    ".venv/**",
    "**/.venv",
    "**/.venv/**",
    "**/__pycache__",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/*.db",
    "**/.pytest_cache",
    "**/.pytest_cache/**",
    "**/.mypy_cache/**",
    "**/.ruff_cache/**",
    "**/tsconfig.tsbuildinfo",
  ]
}

data "archive_file" "pipeline" {
  type        = "zip"
  source_dir  = local.pipeline_dir
  output_path = "${path.module}/.build/watchlist_pipeline.zip"
  excludes = [
    ".env",
    "**/.env",
    "data",
    "data/**",
    ".git",
    ".git/**",
    ".venv",
    ".venv/**",
    "**/.venv",
    "**/.venv/**",
    "**/venv/**",
    "**/node_modules",
    "**/node_modules/**",
    "**/__pycache__",
    "**/__pycache__/**",
    "**/*.pyc",
    "**/.pytest_cache",
    "**/.pytest_cache/**",
    "**/.mypy_cache/**",
    "**/.ruff_cache/**",
    "**/*.log",
  ]
}

data "archive_file" "vm" {
  type        = "zip"
  source_dir  = local.vm_dir
  output_path = "${path.module}/.build/vm.zip"
  excludes = [
    ".env",
    "*.env",
    "**/*.env",
  ]
}

resource "google_storage_bucket_object" "tradelog" {
  bucket         = google_storage_bucket.deploy.name
  name           = "tradelog.zip"
  source         = data.archive_file.tradelog.output_path
  detect_md5hash = data.archive_file.tradelog.output_base64sha256
}

resource "google_storage_bucket_object" "pipeline" {
  bucket         = google_storage_bucket.deploy.name
  name           = "watchlist_pipeline.zip"
  source         = data.archive_file.pipeline.output_path
  detect_md5hash = data.archive_file.pipeline.output_base64sha256
}

resource "google_storage_bucket_object" "vm" {
  bucket         = google_storage_bucket.deploy.name
  name           = "vm.zip"
  source         = data.archive_file.vm.output_path
  detect_md5hash = data.archive_file.vm.output_base64sha256
}

# ------------------------------------------------------------------ network

# Its own VPC, so no rule of the project's "default" network (which usually allows SSH/RDP from
# anywhere) applies to the VM. Set var.network to use an existing network instead.
resource "google_compute_network" "vpc" {
  count                   = var.network == "" ? 1 : 0
  name                    = "${var.name}-vpc"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "subnet" {
  count                    = var.network == "" ? 1 : 0
  name                     = "${var.name}-subnet"
  region                   = var.region
  network                  = google_compute_network.vpc[0].id
  ip_cidr_range            = var.subnet_cidr
  private_ip_google_access = true
}

resource "google_compute_firewall" "ssh" {
  name          = "${var.name}-allow-ssh"
  network       = local.network
  direction     = "INGRESS"
  source_ranges = var.ssh_source_ranges
  target_tags   = local.tags
  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
  # No rule for the app ports: they are reached over Tailscale, never the open internet.
  depends_on = [google_project_service.apis]
}

# Tailscale works through outbound connections, but direct (faster) peer links use UDP 41641.
resource "google_compute_firewall" "tailscale" {
  count         = var.tailscale_direct_udp ? 1 : 0
  name          = "${var.name}-allow-tailscale-udp"
  network       = local.network
  direction     = "INGRESS"
  source_ranges = ["0.0.0.0/0"]
  target_tags   = local.tags
  allow {
    protocol = "udp"
    ports    = ["41641"]
  }
}

# Explicit lowest-priority deny for everything else inbound (GCP denies by default; this documents it).
resource "google_compute_firewall" "deny_all" {
  name          = "${var.name}-deny-all-ingress"
  network       = local.network
  direction     = "INGRESS"
  priority      = 65000
  source_ranges = ["0.0.0.0/0"]
  target_tags   = local.tags
  deny {
    protocol = "all"
  }
}

# Reserved public IP for outbound calls. Kite Connect only accepts orders from a
# registered static IP; an ephemeral IP would change at every weekday start.
# Billed while the VM is stopped too (at a higher, unattached rate).
resource "google_compute_address" "egress" {
  name         = "${var.name}-ip"
  region       = var.region
  address_type = "EXTERNAL"
  network_tier = "PREMIUM"
  lifecycle {
    prevent_destroy = true # a new IP would have to be registered with Kite again
  }
  depends_on = [google_project_service.apis]
}

# ------------------------------------------------------------------ schedules

resource "google_compute_resource_policy" "weekdays" {
  name        = "${var.name}-weekdays"
  region      = var.region
  description = "Paper trading: start every weekday morning, fallback stop in the evening"
  instance_schedule_policy {
    time_zone = var.timezone
    vm_start_schedule {
      schedule = var.start_schedule
    }
    vm_stop_schedule {
      schedule = var.stop_schedule
    }
  }
  depends_on = [google_project_service.apis]
}

# Daily snapshots of the data disk (works while the VM is stopped too).
resource "google_compute_resource_policy" "snapshots" {
  name   = "${var.name}-data-snapshots"
  region = var.region
  snapshot_schedule_policy {
    schedule {
      daily_schedule {
        days_in_cycle = 1
        start_time    = "11:00" # UTC = 16:30 IST, after the day-end power-off
      }
    }
    retention_policy {
      max_retention_days    = 14
      on_source_disk_delete = "KEEP_AUTO_SNAPSHOTS"
    }
    snapshot_properties {
      storage_locations = [var.region]
    }
  }
  depends_on = [google_project_service.apis]
}

# ------------------------------------------------------------------ disks + VM

# Postgres, OpenAlgo, the pipeline's market_data cache, backups and ledgers live on their own
# disk, so the VM can be rebuilt (new image, machine type...) without touching them.
resource "google_compute_disk" "data" {
  name = "${var.name}-data"
  type = "pd-balanced"
  zone = var.zone
  size = var.data_disk_gb
  lifecycle {
    prevent_destroy = true
  }
}

resource "google_compute_disk_resource_policy_attachment" "data_snapshots" {
  name = google_compute_resource_policy.snapshots.name
  disk = google_compute_disk.data.name
  zone = var.zone
}

resource "google_compute_instance" "vm" {
  name                      = var.name
  machine_type              = var.machine_type
  zone                      = var.zone
  tags                      = local.tags
  allow_stopping_for_update = true
  resource_policies         = [google_compute_resource_policy.weekdays.id]

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = var.boot_disk_gb
      type  = "pd-balanced"
    }
  }

  attached_disk {
    source      = google_compute_disk.data.id
    device_name = "${var.name}-data"
  }

  network_interface {
    network    = local.network
    subnetwork = local.subnet_id
    access_config {
      # static public IP for outbound calls (Kite, Telegram, NSE); no inbound app port
      nat_ip       = google_compute_address.egress.address
      network_tier = "PREMIUM"
    }
  }

  service_account {
    email  = google_service_account.vm.email
    scopes = ["cloud-platform"] # access is limited by the IAM roles above
  }

  shielded_instance_config {
    enable_secure_boot          = true
    enable_vtpm                 = true
    enable_integrity_monitoring = true
  }

  metadata = {
    enable-oslogin         = "TRUE"
    block-project-ssh-keys = "TRUE"
    # every stop (day-end, holiday, schedule fallback, manual): Telegram "VM stopping" with the reason
    shutdown-script = "#!/bin/bash\n[ -x /opt/stack/vm/scripts/vm-stopping.sh ] && timeout 25 /opt/stack/vm/scripts/vm-stopping.sh\n"
    # visible marker of the deployed code
    bundle-md5 = "${data.archive_file.tradelog.output_md5} ${data.archive_file.pipeline.output_md5} ${data.archive_file.vm.output_md5}"
    startup-script = templatefile("${path.module}/startup-script.tftpl", {
      tradelog_uri           = "gs://${google_storage_bucket.deploy.name}/${google_storage_bucket_object.tradelog.name}"
      pipeline_uri           = "gs://${google_storage_bucket.deploy.name}/${google_storage_bucket_object.pipeline.name}"
      vm_uri                 = "gs://${google_storage_bucket.deploy.name}/${google_storage_bucket_object.vm.name}"
      data_bucket            = google_storage_bucket.data.name
      external               = google_storage_bucket.external.name
      openalgo_image         = var.openalgo_image
      hostname               = var.name
      data_device            = "/dev/disk/by-id/google-${var.name}-data"
      timezone               = var.timezone
      pipeline_time          = var.pipeline_time
      day_end_time           = var.day_end_poweroff_time
      wait_minutes           = var.day_end_wait_minutes
      ready_check_time       = var.ready_check_time
      fallback_stop_time     = local.fallback_stop_time
      watchdog_stale_seconds = var.watchdog_stale_seconds
    })
  }

  lifecycle {
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }

  depends_on = [
    google_project_iam_member.schedule_agent,
    google_secret_manager_secret_iam_member.s,
    google_storage_bucket_iam_member.vm_read,
    google_storage_bucket_iam_member.vm_data,
    google_storage_bucket_iam_member.vm_external,
  ]
}

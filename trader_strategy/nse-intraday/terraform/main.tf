terraform {
  required_version = ">= 1.5"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.4"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
}

locals {
  secrets = toset(["kite-api-key", "kite-api-secret", "telegram-bot-token"])

  # Either one needs the VM on every weekday.
  scheduled = var.enable_paper_trading || var.enable_recording
}

data "google_project" "this" {}

resource "google_project_service" "apis" {
  for_each = toset([
    "compute.googleapis.com",
    "iam.googleapis.com",
    "iap.googleapis.com",
    "secretmanager.googleapis.com",
    "storage.googleapis.com",
  ])
  service            = each.value
  disable_on_destroy = false
}

# -- Private bucket: program code, shortlist and ledger backups ----------------

resource "google_storage_bucket" "ledger" {
  name                        = var.bucket_name
  location                    = var.region
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"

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

data "archive_file" "app" {
  type        = "zip"
  output_path = "${path.module}/build/app.zip"

  dynamic "source" {
    for_each = setunion(fileset("${path.module}/..", "*.py"), ["config.toml"])
    content {
      filename = source.value
      content  = file("${path.module}/../${source.value}")
    }
  }
}

resource "google_storage_bucket_object" "app" {
  name   = "app/${data.archive_file.app.output_md5}.zip"
  bucket = google_storage_bucket.ledger.name
  source = data.archive_file.app.output_path
}

# -- Secrets: created empty, you add the values --------------------------------

resource "google_secret_manager_secret" "this" {
  for_each  = local.secrets
  secret_id = each.value

  replication {
    auto {}
  }

  depends_on = [google_project_service.apis]
}

# -- The VM's identity: may read these secrets, use this bucket
# and read the bhavcopy bucket, nothing else

resource "google_service_account" "vm" {
  account_id   = "nse-trader"
  display_name = "NSE paper trading VM"
  depends_on   = [google_project_service.apis]
}

resource "google_secret_manager_secret_iam_member" "vm" {
  for_each  = local.secrets
  secret_id = google_secret_manager_secret.this[each.value].id
  role      = "roles/secretmanager.secretAccessor"
  member    = google_service_account.vm.member
}

resource "google_storage_bucket_iam_member" "vm" {
  bucket = google_storage_bucket.ledger.name
  role   = "roles/storage.objectUser"
  member = google_service_account.vm.member
}

resource "google_storage_bucket_iam_member" "bhavcopy" {
  bucket = var.bhavcopy_bucket
  role   = "roles/storage.objectViewer"
  member = google_service_account.vm.member
}

# -- Network: nothing is reachable from the internet. SSH only through Google IAP

resource "google_compute_network" "this" {
  name                    = "nse-trader"
  auto_create_subnetworks = false
  depends_on              = [google_project_service.apis]
}

resource "google_compute_subnetwork" "this" {
  name          = "nse-trader"
  network       = google_compute_network.this.id
  ip_cidr_range = "10.10.0.0/28"
  region        = var.region
}

resource "google_compute_firewall" "iap_ssh" {
  name          = "nse-trader-iap-ssh"
  network       = google_compute_network.this.id
  source_ranges = ["35.235.240.0/20"]

  allow {
    protocol = "tcp"
    ports    = ["22"]
  }
}

resource "google_compute_address" "static" {
  count      = var.enable_static_ip ? 1 : 0
  name       = "nse-trader"
  region     = var.region
  depends_on = [google_project_service.apis]
}

# -- Your access to the VM -----------------------------------------------------

resource "google_project_iam_member" "admin" {
  for_each = toset(["roles/compute.osAdminLogin", "roles/compute.viewer", "roles/iap.tunnelResourceAccessor"])
  project  = var.project_id
  role     = each.value
  member   = "user:${var.admin_email}"
}

resource "google_service_account_iam_member" "admin" {
  service_account_id = google_service_account.vm.name
  role               = "roles/iam.serviceAccountUser"
  member             = "user:${var.admin_email}"
}

# -- Weekday schedule ----------------------------------------------------------

resource "google_project_iam_member" "scheduler" {
  project    = var.project_id
  role       = "roles/compute.instanceAdmin.v1"
  member     = "serviceAccount:service-${data.google_project.this.number}@compute-system.iam.gserviceaccount.com"
  depends_on = [google_project_service.apis]
}

resource "google_compute_resource_policy" "weekdays" {
  name   = "nse-trader-weekdays"
  region = var.region

  instance_schedule_policy {
    time_zone = "Asia/Kolkata"
    vm_start_schedule {
      schedule = var.start_schedule
    }
    vm_stop_schedule {
      schedule = var.stop_schedule
    }
  }

  depends_on = [google_project_iam_member.scheduler]
}

# -- The VM --------------------------------------------------------------------

resource "google_compute_instance" "trader" {
  name                      = "nse-trader"
  machine_type              = var.machine_type
  zone                      = var.zone
  allow_stopping_for_update = true
  resource_policies         = local.scheduled ? [google_compute_resource_policy.weekdays.id] : []

  boot_disk {
    initialize_params {
      image = "debian-cloud/debian-12"
      size  = var.disk_size_gb
      type  = "pd-standard"
    }
  }

  network_interface {
    subnetwork = google_compute_subnetwork.this.id
    access_config {
      nat_ip = var.enable_static_ip ? google_compute_address.static[0].address : null
    }
  }

  service_account {
    email  = google_service_account.vm.email
    scopes = ["cloud-platform"]
  }

  shielded_instance_config {
    enable_secure_boot = true
  }

  # Runs on every boot, so code changes take effect the next time the VM starts.
  metadata = {
    enable-oslogin = "TRUE"
    startup-script = templatefile("${path.module}/startup.sh.tftpl", {
      project = var.project_id
      bucket  = google_storage_bucket.ledger.name
      app     = google_storage_bucket_object.app.name
      chat_id = var.telegram_chat_id
      mode    = var.trading_mode
      paper   = var.enable_paper_trading
      record  = var.enable_recording
      daily   = local.scheduled
      source  = var.bhavcopy_bucket
      prefix  = var.bhavcopy_prefix
    })
  }

  # A newer Debian image or a manual stop must not make Terraform rebuild or restart the VM.
  lifecycle {
    ignore_changes = [boot_disk[0].initialize_params[0].image]
  }

  depends_on = [
    google_secret_manager_secret_iam_member.vm,
    google_storage_bucket_iam_member.vm,
    google_storage_bucket_iam_member.bhavcopy,
  ]
}

###############################################################################
# Watchlist bucket + Vertex AI (Claude) access for the VM
#
#   gs://<watchlist bucket>/
#     inbox/              <- you upload watchlist_<YYYY-MM-DD>.csv here
#     accepted/YYYY/      <- agent_trader moves accepted files here
#     rejected/           <- agent_trader moves rejected files here (+ .errors.txt)
#
#   Format: trade_sniper/docs/WATCHLIST_SPEC.md
###############################################################################

resource "google_storage_bucket" "watchlist" {
  name                        = local.watchlist_bucket
  location                    = var.region
  storage_class               = "STANDARD"
  uniform_bucket_level_access = true
  public_access_prevention    = "enforced"
  force_destroy               = false # never lose the watchlist audit trail by accident
  labels                      = local.labels

  versioning {
    enabled = true
  }

  # processed files: keep for watchlist_retention_days
  lifecycle_rule {
    condition {
      age            = var.watchlist_retention_days
      matches_prefix = ["accepted/", "rejected/"]
    }
    action {
      type = "Delete"
    }
  }

  # old (overwritten / deleted) object versions: keep 30 days
  lifecycle_rule {
    condition {
      days_since_noncurrent_time = 30
      with_state                 = "ARCHIVED"
    }
    action {
      type = "Delete"
    }
  }

  depends_on = [google_project_service.monitoring]
}

# The VM reads inbox/ and moves files to accepted/ or rejected/ - on THIS bucket only.
resource "google_storage_bucket_iam_member" "vm_watchlist" {
  bucket = google_storage_bucket.watchlist.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.vm.email}"
}

# -----------------------------------------------------------------------------
# Vertex AI: Claude for the agent_trader report summary / weekly auditor.
# Enable the Claude models once in the console: Vertex AI > Model Garden > Claude.
# The models are served from the "global" (or us-east5) endpoint, not asia-south1.
# -----------------------------------------------------------------------------
resource "google_project_service" "vertex" {
  count              = var.vertex_ai_enabled ? 1 : 0
  project            = var.project_id
  service            = "aiplatform.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_iam_member" "vm_vertex_user" {
  count   = var.vertex_ai_enabled ? 1 : 0
  project = var.project_id
  role    = "roles/aiplatform.user"
  member  = "serviceAccount:${google_service_account.vm.email}"

  depends_on = [google_project_service.vertex]
}

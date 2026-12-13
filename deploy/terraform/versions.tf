terraform {
  required_version = ">= 1.5"
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
    archive = {
      source  = "hashicorp/archive"
      version = "~> 2.7"
    }
  }
  # Optional: keep state in a bucket instead of this folder.
  # backend "gcs" {
  #   bucket = "YOUR-STATE-BUCKET"
  #   prefix = "trade-sniper-vm"
  # }
}

provider "google" {
  project = var.project_id
  region  = var.region
  zone    = var.zone
  # The Billing Budgets API (optional budget in monitoring.tf), called with your gcloud user login,
  # needs a quota project; this bills that quota to this project instead of failing.
  user_project_override = true
  billing_project       = var.project_id
}

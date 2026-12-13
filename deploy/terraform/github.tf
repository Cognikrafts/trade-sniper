# ------------------------------------------------------------------ GitHub Actions -> deploy bucket
# The deploy workflow (.github/workflows/deploy.yml) logs in with Workload Identity Federation: no key file
# exists anywhere. Only pushes/runs on `github_branch` of the repository `github_repo_id` can get a token, and its
# service account can only write to the deploy bucket. It cannot touch the VM, the secrets or the data.
# The repository is matched by its numeric ID, which survives renames and transfers (the name does not: the
# repo moved from instigateideas/ to Cognikrafts/ and the name-based rule refused it). Forks have other IDs.

locals {
  github = var.github_repo_id != "" ? 1 : 0
}

resource "google_project_service" "github" {
  for_each           = toset(local.github == 1 ? ["iamcredentials.googleapis.com", "sts.googleapis.com"] : [])
  service            = each.value
  disable_on_destroy = false
}

resource "google_iam_workload_identity_pool" "github" {
  count                     = local.github
  workload_identity_pool_id = "${var.name}-github"
  display_name              = "GitHub Actions"
  description               = "Deploys ${var.github_repo} (${var.github_branch}) to the deploy bucket"
  depends_on                = [google_project_service.github]
}

resource "google_iam_workload_identity_pool_provider" "github" {
  count                              = local.github
  workload_identity_pool_id          = google_iam_workload_identity_pool.github[0].workload_identity_pool_id
  workload_identity_pool_provider_id = "github"
  display_name                       = "GitHub OIDC"
  attribute_mapping = {
    "google.subject"          = "assertion.sub"
    "attribute.repository"    = "assertion.repository"
    "attribute.repository_id" = "assertion.repository_id"
    "attribute.ref"           = "assertion.ref"
  }
  # Tokens from any other repository or branch are refused here, before any IAM check.
  attribute_condition = "assertion.repository_id == '${var.github_repo_id}' && assertion.ref == 'refs/heads/${var.github_branch}'"
  oidc {
    issuer_uri = "https://token.actions.githubusercontent.com"
  }
}

resource "google_service_account" "github_deploy" {
  count        = local.github
  account_id   = "${var.name}-gh-deploy"
  display_name = "GitHub Actions: publish releases"
}

resource "google_service_account_iam_member" "github_wif" {
  count              = local.github
  service_account_id = google_service_account.github_deploy[0].name
  role               = "roles/iam.workloadIdentityUser"
  member             = "principalSet://iam.googleapis.com/${google_iam_workload_identity_pool.github[0].name}/attribute.repository_id/${var.github_repo_id}"
}

# objectAdmin (not only create): the workflow overwrites releases/current and prunes old releases.
resource "google_storage_bucket_iam_member" "github_deploy" {
  count  = local.github
  bucket = google_storage_bucket.deploy.name
  role   = "roles/storage.objectAdmin"
  member = "serviceAccount:${google_service_account.github_deploy[0].email}"
}

variable "project_id" {
  description = "GCP project ID."
  type        = string
}

variable "region" {
  description = "Region for the VM, buckets and schedule. asia-south1 = Mumbai."
  type        = string
  default     = "asia-south1"
}

variable "zone" {
  type    = string
  default = "asia-south1-a"
}

variable "name" {
  description = "Base name for the VM and related resources. Also the Tailscale host name."
  type        = string
  default     = "trade-sniper-vm"
}

variable "machine_type" {
  description = "e2-standard-2 (2 vCPU, 8 GB): the pipeline needs about 4 GB with Chromium, plus Postgres, OpenAlgo and tradelog."
  type        = string
  default     = "e2-standard-2"
}

variable "boot_disk_gb" {
  description = "OS + Docker images. Rebuilt freely."
  type        = number
  default     = 30
}

variable "data_disk_gb" {
  description = "Separate disk (/srv/data) for Postgres, OpenAlgo, the pipeline's market_data cache and the ledger. Kept if the VM is recreated; snapshotted daily."
  type        = number
  default     = 30
}

variable "network" {
  description = "Existing VPC network to attach the VM to. Empty (default): Terraform creates <name>-vpc with only the IAP SSH rule."
  type        = string
  default     = ""
}

variable "subnet_cidr" {
  description = "Subnet range of the VM's own VPC (used only when network is empty)."
  type        = string
  default     = "10.20.0.0/24"
}

variable "tailscale_direct_udp" {
  description = "Open UDP 41641 so Tailscale can make direct connections (otherwise it relays through DERP, which still works)."
  type        = bool
  default     = true
}

variable "timezone" {
  type    = string
  default = "Asia/Kolkata"
}

variable "start_schedule" {
  description = "Cron (in var.timezone) when the VM starts. Default: Mon-Fri 06:45. On NSE holidays the VM powers itself off at boot."
  type        = string
  default     = "45 6 * * 1-5"
}

variable "stop_schedule" {
  description = "Fallback stop (cron, var.timezone). The VM normally powers itself off after the day's ledger."
  type        = string
  default     = "30 17 * * 1-5"
}

variable "pipeline_time" {
  description = "HH:MM (var.timezone): the watchlist pipeline starts for the previous trading day."
  type        = string
  default     = "07:00"
  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.pipeline_time))
    error_message = "pipeline_time must be HH:MM (24 h)."
  }
}

variable "day_end_poweroff_time" {
  description = "HH:MM (var.timezone): the day-end job starts waiting for the ledger, backs up, uploads and powers off."
  type        = string
  default     = "15:50"
  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.day_end_poweroff_time))
    error_message = "day_end_poweroff_time must be HH:MM (24 h)."
  }
}

variable "day_end_wait_minutes" {
  description = "How long the day-end job waits for tradelog's day_done marker before powering off anyway. Keep stop_schedule later than day_end_poweroff_time + this."
  type        = number
  default     = 60
}

variable "openalgo_image" {
  description = "OpenAlgo image, pinned. Docker Hub marketcalls/openalgo publishes commit-hash tags (and latest); this is the tag of 2026-12-11."
  type        = string
  default     = "marketcalls/openalgo:9472095"
}

variable "ssh_source_ranges" {
  description = "Who may SSH to the VM. Default: Google IAP only (gcloud compute ssh --tunnel-through-iap)."
  type        = list(string)
  default     = ["35.235.240.0/20"]
}

variable "ready_check_time" {
  description = "HH:MM (var.timezone): pre-market Telegram report on the VM (pipeline, both logins, Analyzer mode, containers)."
  type        = string
  default     = "09:05"
  validation {
    condition     = can(regex("^([01][0-9]|2[0-3]):[0-5][0-9]$", var.ready_check_time))
    error_message = "ready_check_time must be HH:MM (24 h)."
  }
}

variable "watchdog_stale_seconds" {
  description = "Market-hours watchdog: alert when the paper executor has not ticked for this many seconds."
  type        = number
  default     = 300
}

# ------------------------------------------------------------------ off-VM monitor (monitoring.tf)

variable "monitor_enabled" {
  description = "Cloud Function + 3 Cloud Scheduler jobs that alert in Telegram when the VM did not start, went silent or did not stop."
  type        = bool
  default     = true
}

variable "monitor_morning_cron" {
  description = "Check that the VM is up (trading days) or off (holidays). After start_schedule + boot time."
  type        = string
  default     = "20 7 * * 1-5"
}

variable "monitor_ready_cron" {
  description = "Check that the VM sent its pre-market report (ready_check_time)."
  type        = string
  default     = "25 9 * * 1-5"
}

variable "monitor_evening_cron" {
  description = "Check that the VM is off (every day, weekends too). Keep it after stop_schedule. Fridays add the weekly cost and holiday-file check."
  type        = string
  default     = "0 18 * * *"
}

variable "monitor_confirm_success" {
  description = "Also send the one-line \"Day closed: VM stopped\" confirmation each trading evening (false = only problems)."
  type        = bool
  default     = true
}

variable "billing_account_id" {
  description = "Billing account ID (XXXXXX-XXXXXX-XXXXXX) for the optional budget: e-mail at 50/90/100% and the weekly cost message. Empty = no budget. Needs Billing Account Administrator (or Costs Manager)."
  type        = string
  default     = ""
}

variable "budget_amount" {
  description = "Monthly budget (budget_currency, whole units) for the alerts and the weekly cost message."
  type        = number
  default     = 3000
}

variable "budget_currency" {
  description = "Currency of the billing account (INR or USD...). Must match the billing account."
  type        = string
  default     = "INR"
}

# ------------------------------------------------------------------ control bot (monitoring.tf)

variable "start_window_open" {
  description = "HH:MM: on trading days the control bot's /start works from this time until 15:30 (earlier needs /start force)."
  type        = string
  default     = "06:00"
}

variable "autostop_warn_minutes" {
  description = "Minutes before an /autostop or a maintenance auto-stop that the warning (with buttons) is sent."
  type        = number
  default     = 5
}

variable "force_autostop_hours" {
  description = "/start force (maintenance): auto-stop after this many hours."
  type        = number
  default     = 2
}

variable "force_max_hours" {
  description = "/start force: the +1 h button can extend the session up to this many hours."
  type        = number
  default     = 6
}

variable "vm_hourly_inr" {
  description = "Rough VM cost per hour in rupees (e2-standard-2 Mumbai + disks), only for the bot's cost hint."
  type        = number
  default     = 8
}

# ------------------------------------------------------------------ GitHub deploys (github.tf)

variable "github_repo" {
  description = "owner/name of the GitHub repository (shown in descriptions only; access is checked by github_repo_id)."
  type        = string
  default     = "Cognikrafts/trade-sniper"
}

variable "github_repo_id" {
  description = "Numeric ID of that repository, which never changes on rename/transfer: https://api.github.com/repos/<owner>/<name> -> \"id\". \"\" = no GitHub access (publish with deploy/release/publish.py from your PC)."
  type        = string
  default     = "1468220680"
}

variable "github_branch" {
  description = "Only workflow runs on this branch can publish."
  type        = string
  default     = "master"
}

###############################################################################
# Inputs. Set values in terraform.tfvars (copy terraform.tfvars.example).
###############################################################################

# ---------------------------------------------------------------- project ----
variable "project_id" {
  description = "GCP project ID that will hold everything."
  type        = string
}

variable "region" {
  description = "GCP region. asia-south1 = Mumbai (lowest latency to Indian brokers)."
  type        = string
  default     = "asia-south1"
}

variable "zone" {
  description = "GCP zone inside the region."
  type        = string
  default     = "asia-south1-a"
}

variable "name_prefix" {
  description = "Prefix for every resource name (lowercase letters, digits, hyphens)."
  type        = string
  default     = "trade-sniper"

  validation {
    condition     = can(regex("^[a-z][a-z0-9-]{1,18}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3-20 chars: lowercase letters, digits, hyphens; start with a letter."
  }
}

variable "labels" {
  description = "Extra labels added to resources."
  type        = map(string)
  default     = {}
}

variable "timezone" {
  description = "IANA timezone for schedules and messages."
  type        = string
  default     = "Asia/Kolkata"
}

# ---------------------------------------------------------------- network ----
variable "subnet_cidr" {
  description = "CIDR for the dedicated subnet."
  type        = string
  default     = "10.10.0.0/24"
}

variable "extra_ssh_source_ranges" {
  description = "Optional extra CIDRs allowed to SSH directly (normally empty: use IAP)."
  type        = list(string)
  default     = []
}

variable "ssh_members" {
  description = "Optional IAM members (e.g. \"user:me@gmail.com\") granted IAP tunnel + OS Login admin. Project Owners don't need this."
  type        = list(string)
  default     = []
}

# --------------------------------------------------------------------- vm ----
variable "machine_type" {
  description = "VM size. e2-medium (2 vCPU, 4 GB) runs OpenAlgo + nse_data + agent_trader together."
  type        = string
  default     = "e2-medium"
}

variable "image" {
  description = "Boot image."
  type        = string
  default     = "ubuntu-os-cloud/ubuntu-2404-lts-amd64"
}

variable "boot_disk_size_gb" {
  description = "Boot disk size in GB."
  type        = number
  default     = 30 # nse_data keeps a raw XBRL archive

  validation {
    condition     = var.boot_disk_size_gb >= 10
    error_message = "boot_disk_size_gb must be at least 10."
  }
}

variable "boot_disk_type" {
  description = "pd-standard (cheapest) or pd-balanced (faster)."
  type        = string
  default     = "pd-standard"

  validation {
    condition     = contains(["pd-standard", "pd-balanced", "pd-ssd"], var.boot_disk_type)
    error_message = "boot_disk_type must be pd-standard, pd-balanced or pd-ssd."
  }
}

variable "swap_size_gb" {
  description = "Swap file size created on first boot."
  type        = number
  default     = 2
}

variable "deletion_protection" {
  description = "Block VM deletion (set false before `terraform destroy`)."
  type        = bool
  default     = true
}

# --------------------------------------------------------------- openalgo ----
variable "openalgo_repo" {
  description = "OpenAlgo git repository."
  type        = string
  default     = "https://github.com/marketcalls/openalgo.git"
}

variable "openalgo_ref" {
  description = "Branch or tag to check out. Pinned to a release tag (v2.0.3.5, 2026-11-20) for predictable upgrades."
  type        = string
  default     = "openalgo-sdk-2-3-0-pocketful"
}

variable "openalgo_valid_brokers" {
  description = "VALID_BROKERS written to OpenAlgo's .env."
  type        = string
  default     = "zerodha"
}

variable "auto_install_openalgo" {
  description = "false = manual mode: first boot only prepares the VM, you run `sudo /opt/openalgo-ops/install-openalgo.sh` over SSH. true = run it automatically on first boot."
  type        = bool
  default     = false
}

variable "kite_redirect_url" {
  description = "Redirect URL to register in the Kite developer console (SSH-tunnel mode)."
  type        = string
  default     = "http://127.0.0.1:5000/zerodha/callback"
}

# --------------------------------------------------------------- schedule ----
variable "schedule_enabled" {
  description = "Attach the start/stop instance schedule."
  type        = bool
  default     = true
}

variable "schedule_start_cron" {
  description = "VM start (cron, in var.timezone)."
  type        = string
  default     = "0 8 * * 1-5"
}

variable "schedule_stop_cron" {
  description = "VM stop (cron, in var.timezone)."
  type        = string
  default     = "30 17 * * 1-5"
}

variable "nse_holidays" {
  description = "NSE trading holidays (YYYY-MM-DD). On these days the VM sends a Telegram note and powers off right after the scheduled start."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for d in var.nse_holidays : can(regex("^\\d{4}-\\d{2}-\\d{2}$", d))])
    error_message = "nse_holidays entries must be YYYY-MM-DD."
  }
}

variable "holiday_window_start" {
  description = "HH:MM. Holiday auto-shutdown only fires if the VM boots between start and end (so a manual start later in the day is left alone)."
  type        = string
  default     = "07:45"
}

variable "holiday_window_end" {
  description = "HH:MM. See holiday_window_start."
  type        = string
  default     = "08:45"
}

variable "trade_summary_time" {
  description = "HH:MM (var.timezone) when the VM sends the trade/positions/holdings summary. Must be before the stop time."
  type        = string
  default     = "15:31"

  validation {
    condition     = can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", var.trade_summary_time))
    error_message = "trade_summary_time must be HH:MM."
  }
}

# -------------------------------------------------------------- snapshots ----
variable "snapshot_enabled" {
  description = "Daily boot-disk snapshots."
  type        = bool
  default     = true
}

variable "snapshot_start_time_utc" {
  description = "Snapshot start time in UTC (HH:00). 12:30 UTC = 18:00 IST (VM already stopped at 17:30)."
  type        = string
  default     = "12:30"
}

variable "snapshot_retention_days" {
  description = "Days to keep snapshots."
  type        = number
  default     = 14
}

# ------------------------------------------------------------- monitoring ----
variable "telegram_chat_id" {
  description = "Telegram chat ID that receives all notifications. The bot TOKEN goes to Secret Manager, not here."
  type        = string

  validation {
    condition     = can(regex("^-?[0-9]+$", var.telegram_chat_id))
    error_message = "telegram_chat_id must be numeric (groups start with -)."
  }
}

variable "morning_check_cron" {
  description = "Cloud Scheduler cron for the 'VM not running' check (var.timezone)."
  type        = string
  default     = "10 9 * * 1-5"
}

variable "evening_check_cron" {
  description = "Cloud Scheduler cron for the 'VM stopped?' check (var.timezone). Must be after the stop time."
  type        = string
  default     = "40 17 * * 1-5"
}

variable "billing_summary_weekday" {
  description = "Day the evening check also sends the weekly billing message (separate message)."
  type        = string
  default     = "Fri"

  validation {
    condition     = contains(["Mon", "Tue", "Wed", "Thu", "Fri"], var.billing_summary_weekday)
    error_message = "billing_summary_weekday must be Mon..Fri (the evening job runs on weekdays)."
  }
}

variable "confirm_success_messages" {
  description = "Also send the 'all OK' messages (VM stopped successfully, holiday shutdown confirmed), not only alerts."
  type        = bool
  default     = true
}

variable "login_check_times" {
  description = "HH:MM times (var.timezone) when the VM checks whether Kite is logged in. The last one sends the 'market opens' warning."
  type        = list(string)
  default     = ["08:20", "08:40", "09:05"]

  validation {
    condition     = length(var.login_check_times) > 0 && alltrue([for t in var.login_check_times : can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", t))])
    error_message = "login_check_times must be a non-empty list of HH:MM."
  }
}

variable "schedule_stop_time" {
  description = "HH:MM of the scheduled stop (used only to label the 'VM stopping' message as scheduled vs manual). Keep in sync with schedule_stop_cron."
  type        = string
  default     = "17:30"

  validation {
    condition     = can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", var.schedule_stop_time))
    error_message = "schedule_stop_time must be HH:MM."
  }
}

variable "schedule_start_time" {
  description = "HH:MM of the scheduled start. Keep in sync with schedule_start_cron. A /start force session begun earlier on a trading day hands over to the normal day at this time."
  type        = string
  default     = "08:00"

  validation {
    condition     = can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", var.schedule_start_time))
    error_message = "schedule_start_time must be HH:MM."
  }
}

# ------------------------------------------------------- telegram control ----
variable "telegram_allowed_user_ids" {
  description = "Telegram user IDs allowed to send bot commands (numbers as strings). Empty = anyone in telegram_chat_id (fine for a private chat; set it for groups)."
  type        = list(string)
  default     = []

  validation {
    condition     = alltrue([for u in var.telegram_allowed_user_ids : can(regex("^[0-9]+$", u))])
    error_message = "telegram_allowed_user_ids must be numeric user IDs."
  }
}

variable "market_open_time" {
  description = "HH:MM. Earliest /autostop time."
  type        = string
  default     = "09:15"

  validation {
    condition     = can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", var.market_open_time))
    error_message = "market_open_time must be HH:MM."
  }
}

variable "market_close_time" {
  description = "HH:MM. Latest /autostop time and end of the /start window."
  type        = string
  default     = "15:30"

  validation {
    condition     = can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", var.market_close_time))
    error_message = "market_close_time must be HH:MM."
  }
}

variable "start_window_open" {
  description = "HH:MM. /start is allowed from this time until market_close_time on trading days."
  type        = string
  default     = "08:00"

  validation {
    condition     = can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", var.start_window_open))
    error_message = "start_window_open must be HH:MM."
  }
}

variable "autostop_warn_minutes" {
  description = "Minutes before an auto-stop (one-time or maintenance) that the warning is sent."
  type        = number
  default     = 5

  validation {
    condition     = var.autostop_warn_minutes >= 1 && var.autostop_warn_minutes <= 30
    error_message = "autostop_warn_minutes must be 1-30."
  }
}

variable "force_autostop_hours" {
  description = "/start force: the maintenance session stops itself after this many hours."
  type        = number
  default     = 2

  validation {
    condition     = var.force_autostop_hours > 0 && var.force_autostop_hours <= 12
    error_message = "force_autostop_hours must be >0 and <=12."
  }
}

variable "force_max_hours" {
  description = "/start force: '+1 h' can extend the session up to this many hours after the start."
  type        = number
  default     = 6

  validation {
    condition     = var.force_max_hours > 0 && var.force_max_hours <= 24
    error_message = "force_max_hours must be >0 and <=24."
  }
}

variable "vm_hourly_inr" {
  description = "Approximate VM cost per hour incl. GST (e2-medium + static IP + disk, asia-south1), only used in Telegram cost hints."
  type        = number
  default     = 3.9
}

variable "billing_enabled" {
  description = "Create the budget (data feed only, no alert emails) + weekly billing summary. Needs Billing Account Costs Manager on the billing account."
  type        = bool
  default     = true
}

variable "billing_account_id" {
  description = "Billing account ID (XXXXXX-XXXXXX-XXXXXX). Required when billing_enabled = true."
  type        = string
  default     = ""

  validation {
    condition     = var.billing_account_id == "" || can(regex("^[A-Z0-9]{6}-[A-Z0-9]{6}-[A-Z0-9]{6}$", var.billing_account_id))
    error_message = "billing_account_id must look like 012345-6789AB-CDEF01."
  }
}

variable "budget_reference_amount" {
  description = "Reference amount (in billing currency, e.g. INR) shown as 'of X' in the weekly summary. No alerts are sent."
  type        = number
  default     = 1000
}

variable "budget_currency" {
  description = "Billing account currency code (INR for Indian accounts)."
  type        = string
  default     = "INR"
}

# ----------------------------------------------------------- trade_sniper ----
# The private GitHub repo that holds trade_sniper/ (infra, nse_data, agent_trader).
# The VM clones it with a read-only deploy key stored in Secret Manager
# (secret "<prefix>-github-deploy-key", value added by you - see outputs).
variable "trade_sniper_repo" {
  description = "SSH clone URL of the private trade_sniper repo, e.g. git@github.com:you/trade_sniper.git. Empty = skip nse_data/agent_trader install."
  type        = string
  default     = ""

  validation {
    condition     = var.trade_sniper_repo == "" || can(regex("^git@github\\.com:[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+(\\.git)?$", var.trade_sniper_repo))
    error_message = "trade_sniper_repo must be an SSH URL like git@github.com:owner/repo.git (or empty)."
  }
}

variable "trade_sniper_ref" {
  description = "Branch or tag of the trade_sniper repo to deploy."
  type        = string
  default     = "main"
}

variable "auto_install_trade_sniper" {
  description = "true = install nse_data (+ agent_trader placeholder) on boot once the deploy key secret has a value. false = run /opt/openalgo-ops/install-trade-sniper.sh yourself."
  type        = bool
  default     = false
}

# ---------------------------------------------------------------- nse_data ----
variable "nse_data_tick_interval_min" {
  description = "Minutes between nse_data results-pipeline ticks while the VM is up."
  type        = number
  default     = 5

  validation {
    condition     = var.nse_data_tick_interval_min >= 1 && var.nse_data_tick_interval_min <= 60
    error_message = "nse_data_tick_interval_min must be 1-60."
  }
}

variable "nse_data_refdata_times" {
  description = "HH:MM times (var.timezone) for the daily reference-data snapshot (bhavcopy, 52w, bands, surveillance, corporate actions). Later runs retry only the failed datasets and exit at once when the snapshot is complete. Keep them after VM start and before agent_trader PLAN (08:30)."
  type        = list(string)
  default     = ["08:05", "08:12", "08:20", "08:27"]

  validation {
    condition     = length(var.nse_data_refdata_times) > 0 && alltrue([for t in var.nse_data_refdata_times : can(regex("^([01]\\d|2[0-3]):[0-5]\\d$", t))])
    error_message = "nse_data_refdata_times must be a non-empty list of HH:MM."
  }
}

variable "nse_data_memory_max" {
  description = "systemd MemoryMax for nse_data jobs (pandas/lxml)."
  type        = string
  default     = "1G"
}

# --------------------------------------------------------------- watchlist ----
variable "watchlist_bucket_name" {
  description = "GCS bucket for watchlist CSVs (globally unique). Empty = \"<prefix>-watchlist\". If that name is taken, set e.g. \"trade-sniper-watchlist-<project number>\"."
  type        = string
  default     = ""
}

variable "watchlist_retention_days" {
  description = "Days to keep processed watchlists under accepted/ and rejected/."
  type        = number
  default     = 365
}

# ------------------------------------------------------------------ claude ----
variable "vertex_ai_enabled" {
  description = "Enable the Vertex AI API and let the VM service account call Claude models (agent_trader report summary / auditor). Enable the Claude models once in Model Garden."
  type        = bool
  default     = true
}

# Set your values in terraform.tfvars (copy terraform.tfvars.example).
# API keys and the Telegram bot token are NOT variables: Terraform would save them
# in its state file. Add them to Secret Manager as shown in GETTING_STARTED.md.

variable "project_id" {
  description = "Your personal GCP project ID"
  type        = string
}

variable "bucket_name" {
  description = "Name for the private ledger bucket. Must be unique across all of Google Cloud."
  type        = string
}

variable "bhavcopy_bucket" {
  description = "Your existing bucket with the daily NSE bhavcopy files. Access is read-only."
  type        = string
}

variable "bhavcopy_prefix" {
  description = "Folder inside that bucket, such as bhavcopy/. Empty means the whole bucket."
  type        = string
  default     = ""

  validation {
    condition     = can(regex("^[A-Za-z0-9._/=-]*$", var.bhavcopy_prefix))
    error_message = "Use only letters, digits and . _ / = - in bhavcopy_prefix."
  }
}

variable "enable_paper_trading" {
  description = "Turns on the weekday schedule and paper trading. Leave false until the backtest passes."
  type        = bool
  default     = false
}

variable "enable_recording" {
  description = "Turns on the weekday schedule and price recording. Independent of paper trading."
  type        = bool
  default     = false
}

variable "admin_email" {
  description = "Google account allowed to log in to the VM"
  type        = string
}

variable "telegram_chat_id" {
  description = "Telegram chat that receives the alerts"
  type        = string

  validation {
    condition     = can(regex("^-?[0-9]+$", var.telegram_chat_id))
    error_message = "telegram_chat_id must be a number, such as 123456789."
  }
}

variable "region" {
  type    = string
  default = "asia-south1"
}

variable "zone" {
  type    = string
  default = "asia-south1-a"
}

variable "machine_type" {
  type    = string
  default = "e2-micro"
}

variable "disk_size_gb" {
  type    = number
  default = 10
}

variable "start_schedule" {
  description = "Cron, IST. GCP can start the VM up to 15 minutes late."
  type        = string
  default     = "15 8 * * 1-5"
}

variable "stop_schedule" {
  description = "Cron, IST. Keep this after 15:30."
  type        = string
  default     = "45 15 * * 1-5"
}

variable "enable_static_ip" {
  description = "Only needed for live orders. Billed all month, even while the VM is off."
  type        = bool
  default     = false
}

variable "trading_mode" {
  description = "Only paper is available. Live trading is not built yet."
  type        = string
  default     = "paper"

  validation {
    condition     = var.trading_mode == "paper"
    error_message = "Only \"paper\" is available. Live trading is not built yet."
  }
}

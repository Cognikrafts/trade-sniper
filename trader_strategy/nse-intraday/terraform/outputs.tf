locals {
  ssh = "gcloud compute ssh ${google_compute_instance.trader.name} --project ${var.project_id} --zone ${var.zone} --tunnel-through-iap"
}

output "login_command" {
  description = "Run every trading morning before 9:10"
  value       = "${local.ssh} -- -t sudo nse-login"
}

output "emergency_stop_command" {
  value = "${local.ssh} -- -t sudo nse-stop"
}

output "log_command" {
  value = "${local.ssh} -- -t sudo journalctl -u nse-trader -n 100"
}

output "recorder_log_command" {
  value = "${local.ssh} -- -t sudo journalctl -u nse-recorder -n 100"
}

output "download_recordings_command" {
  value = "gcloud storage cp --recursive gs://${google_storage_bucket.ledger.name}/ticks ."
}

output "start_vm_command" {
  description = "For a backtest on an evening or weekend. Wait about 3 minutes before connecting."
  value       = "gcloud compute instances start ${google_compute_instance.trader.name} --project ${var.project_id} --zone ${var.zone}"
}

output "backtest_command" {
  description = "Switches the VM off when it ends. Add --final only for the one-time final test."
  value       = "${local.ssh} -- -t sudo nse-backtest"
}

output "backtest_log_command" {
  value = "${local.ssh} -- -t sudo journalctl -u 'nse-backtest@*' -n 100"
}

output "download_reports_command" {
  value = "gcloud storage cp --recursive gs://${google_storage_bucket.ledger.name}/backtest ."
}

output "download_ledger_command" {
  value = "gcloud storage cp gs://${google_storage_bucket.ledger.name}/ledger/ledger.xlsx ."
}

output "static_ip" {
  description = "Add this to your Kite developer profile before live trading"
  value       = var.enable_static_ip ? google_compute_address.static[0].address : "not enabled"
}

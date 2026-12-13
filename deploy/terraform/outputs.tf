output "vm_name" {
  value = google_compute_instance.vm.name
}

output "static_ip" {
  description = "The VM's fixed public IP. Register it in the Kite Connect developer console (app settings) before live trading."
  value       = google_compute_address.egress.address
}

output "data_bucket" {
  value = google_storage_bucket.data.name
}

output "external_calls_bucket" {
  value = google_storage_bucket.external.name
}

output "ssh" {
  description = "SSH into the VM (through Google IAP, no public SSH port needed)."
  value       = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --tunnel-through-iap"
}

output "add_secrets" {
  description = "Store (or update) the four secret values. Run from the folder that holds each file."
  value = {
    tradelog_env      = "gcloud secrets versions add tradelog-env --data-file=tradelog.env"
    openalgo_env      = "gcloud secrets versions add openalgo-env --data-file=openalgo.env"
    watchlist_env     = "gcloud secrets versions add watchlist-env --data-file=watchlist.env"
    tailscale_authkey = "gcloud secrets versions add tailscale-authkey --data-file=tskey.txt"
  }
}

output "upload_market_data" {
  description = "One-time: copy your local market_data into the data bucket, so the first run needs no bhavcopy backfill."
  value       = "gcloud storage rsync --recursive \"${local.pipeline_dir}/data/market_data\" gs://${google_storage_bucket.data.name}/market_data"
}

output "upload_external_calls" {
  description = "Hand a broker/other CSV to the app (tradelog checks it and asks for your approval in Telegram)."
  value       = "gcloud storage cp my_calls.csv gs://${google_storage_bucket.external.name}/inbox/"
}

output "tailscale_urls" {
  description = "Replace <tailnet> with your tailnet name (login.tailscale.com/admin/dns)."
  value = {
    openalgo            = "https://${var.name}.<tailnet>.ts.net/"
    openalgo_kite_url   = "https://${var.name}.<tailnet>.ts.net/zerodha/callback  (Redirect URL of the paid Kite Connect app)"
    tradelog            = "https://${var.name}.<tailnet>.ts.net:8443/"
    tradelog_public_url = "https://${var.name}.<tailnet>.ts.net:8443  (PUBLIC_BASE_URL in tradelog-env)"
  }
}

output "redeploy_now" {
  description = "Apply new code/secrets without waiting for tomorrow's boot: rerun the boot script on the VM."
  value       = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --tunnel-through-iap --command 'sudo google_metadata_script_runner startup'"
}

output "monitor_test" {
  description = "Run an off-VM check now (sends its Telegram message only if there is something to say; evening also confirms a stopped VM)."
  value = var.monitor_enabled ? {
    morning = "gcloud scheduler jobs run ${var.name}-monitor-morning --location ${var.region}"
    ready   = "gcloud scheduler jobs run ${var.name}-monitor-ready --location ${var.region}"
    evening = "gcloud scheduler jobs run ${var.name}-monitor-evening --location ${var.region}"
    logs    = "gcloud functions logs read ${var.name}-monitor --region ${var.region} --gen2 --limit 20"
  } : null
}

output "vm_checks" {
  description = "Run the VM's own reports by hand (over IAP SSH)."
  value = {
    vm_up    = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --tunnel-through-iap --command 'sudo /opt/stack/vm/scripts/vm-up.sh'"
    ready    = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --tunnel-through-iap --command 'sudo systemctl start stack-ready'"
    watchdog = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --tunnel-through-iap --command 'sudo /opt/stack/vm/scripts/watchdog.sh'"
    timers   = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --tunnel-through-iap --command 'systemctl list-timers stack-*'"
  }
}

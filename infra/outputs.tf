output "static_ip" {
  description = "Register this IPv4 as the static IP of your Kite Connect app."
  value       = google_compute_address.static.address
}

output "vm_name" {
  value = google_compute_instance.vm.name
}

output "ssh_command" {
  description = "Plain SSH through IAP."
  value       = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --project ${var.project_id} --tunnel-through-iap"
}

output "tunnel_command" {
  description = "SSH tunnel; keep it open, then browse http://127.0.0.1:5000"
  value       = "gcloud compute ssh ${google_compute_instance.vm.name} --zone ${var.zone} --project ${var.project_id} --tunnel-through-iap -- -N -L 5000:127.0.0.1:5000"
}

output "kite_redirect_url" {
  description = "Redirect URL to register in the Kite developer console."
  value       = var.kite_redirect_url
}

output "watchlist_bucket" {
  description = "Upload watchlist CSVs to gs://<this>/inbox/ (format: docs/WATCHLIST_SPEC.md)."
  value       = google_storage_bucket.watchlist.name
}

output "watchlist_upload_command" {
  value = "gcloud.cmd storage cp watchlist_YYYY-MM-DD.csv gs://${google_storage_bucket.watchlist.name}/inbox/"
}

output "secret_commands" {
  description = "PowerShell commands to store the secret values (trailing newline is stripped by the readers)."
  value = {
    telegram_bot_token = "'<BOT_TOKEN>' | gcloud.cmd secrets versions add ${google_secret_manager_secret.telegram_bot_token.secret_id} --project ${var.project_id} --data-file=-"
    openalgo_api_key   = "'<OPENALGO_API_KEY>' | gcloud.cmd secrets versions add ${google_secret_manager_secret.openalgo_api_key.secret_id} --project ${var.project_id} --data-file=-"
    github_deploy_key  = "gcloud.cmd secrets versions add ${google_secret_manager_secret.github_deploy_key.secret_id} --project ${var.project_id} --data-file=trade_sniper_deploy_key"
  }
}

output "monitor_function_uri" {
  value = google_cloudfunctions2_function.monitor.service_config[0].uri
}

output "bot_function_uri" {
  value = google_cloudfunctions2_function.bot.service_config[0].uri
}

output "telegram_webhook_command" {
  description = "Run once after the bot token secret is stored (and after changing the token): registers the webhook + command menu."
  value       = "gcloud.cmd functions call ${google_cloudfunctions2_function.monitor.name} --gen2 --region ${var.region} --project ${var.project_id} --data '{\\\"action\\\":\\\"set_webhook\\\"}'"
}

output "next_steps" {
  value = <<-EOT
    1. Store the Telegram bot token (see secret_commands output).
    2. SSH in (ssh_command output) and run:  sudo /opt/openalgo-ops/install-openalgo.sh
    3. Open the tunnel (tunnel_command output), browse http://127.0.0.1:5000,
       create the admin account and enable TOTP.
    4. Kite developer console: redirect URL = ${var.kite_redirect_url}
                               static IP    = ${google_compute_address.static.address}
    5. OpenAlgo > Broker Configuration > Zerodha: save API key/secret, then log in.
    6. OpenAlgo > API Key: generate, store it in secret ${google_secret_manager_secret.openalgo_api_key.secret_id}.
    7. On the VM:  sudo /opt/openalgo-ops/oa_ops.py test   and   sudo /opt/openalgo-ops/oa_ops.py summary
    8. Telegram commands: run the telegram_webhook_command output once, then send /help to the bot.
    9. trade_sniper code (nse_data + agent_trader):
         ssh-keygen -t ed25519 -N "" -C trade-sniper-vm -f trade_sniper_deploy_key
         GitHub repo > Settings > Deploy keys > add trade_sniper_deploy_key.pub (read-only)
         store the private key (secret_commands.github_deploy_key), set trade_sniper_repo, terraform apply,
         then on the VM:  sudo /opt/openalgo-ops/install-trade-sniper.sh
         smoke test:     sudo -u nse_data /opt/trade_sniper/nse_data/run.sh refdata --dry-run
   10. Watchlist: upload to gs://${google_storage_bucket.watchlist.name}/inbox/ (docs/WATCHLIST_SPEC.md).
  EOT
}

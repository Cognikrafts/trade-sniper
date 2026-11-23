# trade_sniper

trade_sniper runs a rules-based NSE cash-delivery strategy (RULEBOOK-IN v1.0) on Zerodha Kite.
All the parts run on **one GCP VM**.

```
trade-sniper-vm (e2-medium, asia-south1, static IP whitelisted in Kite, 08:00-17:30 IST Mon-Fri)
├── OpenAlgo        127.0.0.1:5000   broker gateway (holds the Kite session; daily manual login)
├── nse_data        timers           NSE reference snapshot (08:05) + quarterly results pipeline
└── agent_trader    service          rulebook engine: watchlist -> PLAN -> EXECUTE -> CLOSE  (orders only if ORDERS_ENABLED)

GCS  trade-sniper-watchlist   watchlist CSVs (inbox/ -> accepted/ | rejected/)
Secret Manager                Telegram token, OpenAlgo API key, GitHub deploy key
Vertex AI                     Claude (report summary / weekly auditor, later)
```

| Folder | What | Status |
|---|---|---|
| [`infra/`](infra/README.md) | Terraform + VM scripts (from `openalgo-gcp`, refactored) | Ready to deploy |
| [`nse_data/`](nse_data/README.md) | NSE reference snapshot + results pipeline (from `nse_results_pipeline`) | 156 tests; refdata verified live |
| [`agent_trader/`](agent_trader/README.md) | Rulebook agents | All agents built (154 tests, T1–T24); starts in shadow, then paper |
| [`docs/`](docs/) | Rulebook, architecture, build plan, ledger template, [watchlist spec](docs/WATCHLIST_SPEC.md) | Spec |
| `reference/agent_trader_bundle/` | Original starter bundle (JSON) | Reference only |

## Phases

| # | Phase | Status |
|---|---|---|
| 0 | Repo scaffold | done |
| 1 | Infra (one VM, schedule, bucket, Vertex AI, deploy key) | done |
| — | nse_data reference snapshot (strict: no buys without it) | done |
| 2 | Watchlist intake (A12 interface, E1) | done |
| 3 | Core agents: orchestrator, calendar guard, OpenAlgo adapter, market data, reconciliation, bookkeeper, reporter | done (shadow) |
| 4 | Engine + risk gatekeeper (R1–R11, E1–E10, T1–T24) | done |
| 5 | Shadow mode (15 trading days of reviewed plans) | **your step after deploy** |
| 6 | Execution + paper trading (OpenAlgo Analyzer, ≥ 3 months) | execution done; paper trading = your step |
| 7 | Live, automatic | code ready, locked (two-step unlock) |
| 8 | Claude add-ons (Vertex AI) | done (optional, off by default) |

## Quick start

1. Deploy the infra and install OpenAlgo: [`infra/README.md`](infra/README.md).
2. Push this folder to your private GitHub repo, add the deploy key, and run `install-trade-sniper.sh` on the VM.
3. Upload a watchlist following [`docs/WATCHLIST_SPEC.md`](docs/WATCHLIST_SPEC.md).

## Tests

```powershell
cd nse_data; uv venv --python 3.12; uv pip install -r requirements.txt; .venv\Scripts\python -m pytest -q
cd ..\agent_trader; uv venv --python 3.12; uv pip install -r requirements.txt pytest; .venv\Scripts\python -m pytest -q
cd ..\infra; python -m unittest discover -s tests
```

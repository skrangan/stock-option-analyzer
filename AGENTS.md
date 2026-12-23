# Stock & Options Quantitative Analyzer — Remote Agent Handbook

FastAPI backend serving:
- **Web UI:** `https://kash.sh/stocks/` (`static/index.html`) — member JWT auth shared with HUKUM 2.
- **REST API v1:** `https://kash.sh/api/v1/*` (`api_v1_router.py`, `api_v1_cache.py`, `api_v1_auth.py`).
- **OpenAPI 3.1 Contract:** `https://kash.sh/api/v1/openapi.json` (generated directly from Pydantic models).
- **MCP Server (Streamable HTTP):** `https://kash.sh/mcp` (`mcp_server.py`) with 7 tools.

## Architecture Notes
- **Core Math (single source of truth):** `stock_core.py` and `options_core.py` power BOTH the web UI and `/api/v1/*` + `/mcp`. Never duplicate calculation logic.
- **Path A Options Analytics:** `compute_options_chain_summary()` computes ATM Greeks (`delta`, `gamma`, `theta`, `vega`, `rho`), ATM IV (0.05 floor to drop bogus after-hours quotes), Expected Move, Max Pain, Put/Call Ratio, Dealer GEX (`usd_per_1pct_move`), and Buy/Sell Premium verdict vs 30d RV. `iv_rank_pct` / `iv_percentile_pct` stay `null` (Yahoo lacks 1Y IV history).
- **§15.6 Parity Fixture:** Replaying `MSFT`, `call`, `2026-12-28`, strike `460`, premium `9.18` (1 contract, flat `sigma=28%`, `r=4.5%`) must match `UNFAVORABLE (-45/100)`, total investment `$918`, breakeven `$469.18 (+2.2%)`, PoP `25%`, theta `-$62.63`, swing `3.3%`, hurdle `$1.29 (0.28%)`, delta power `$48.52`, crossover Day 2.
- **Freshness & Caching:** Market-hours aware SWR cache in `api_v1_cache.py` (`Semaphore(4)`, `MAX_CACHE_ENTRIES=150`), restart-safe JSON snapshots, stable `ETag` computed from `data` + `data_fetched_at` (never `as_of`), `Cache-Control: private`.
- **Auth:** API keys (`kash_live_*`, SHA-256 hashed in PostgreSQL `public.api_keys`). Owner emails (`saiskrangan@gmail.com`, `skrangan@ymail.com`) are unlimited & rate-limit exempt. Regular members: 5 active keys max, 60 rpm.

## Deployment
- **Auto-deploys on `git push origin main`** via `.github/workflows/deploy.yml` → `/opt/stocks-analyzer/` on `kash-sh-vm` (`136.66.195.144`), restarting `stocks-kash` and checking `https://kash.sh/api/v1/health`.
- Validate locally before pushing: `python3 -m py_compile server.py stock_core.py options_core.py api_v1_cache.py api_v1_auth.py api_v1_router.py mcp_server.py`.
- Keep the pre-login AAPL HTML labeled `"Sample snapshot (static)"` (never bare `"Live"`).

---
schema: argos-agent-context/v1
project: argos
version: 2.0.0
repository: https://github.com/Awdball/argos.git
container_image: ghcr.io/awdball/argos:latest
runtime: python >= 3.10 (docker: python:3.12-slim)
database: PostgreSQL 16+ (psycopg) or SQLite (tests/local)
entrypoint: python -m argos.main
test_command: .venv/bin/pytest -v
homelab_runbook_ref: Awdball/infra:docs/ARGOS_RUNBOOK.md
---

# AGENTS.md — Argos Machine-Readable Architecture & Engineering Spec

This document provides complete, self-contained architectural context for AI coding agents and engineers working on `Awdball/argos`. Homelab-specific cluster topology, secret provisioning, and Flux CD deployment procedures live separately in the private infrastructure repository (`Awdball/infra:docs/ARGOS_RUNBOOK.md`).

---

## 1. Repository & Module Map

| Path | Key Symbols | Responsibility |
| :--- | :--- | :--- |
| `pyproject.toml` | `project.scripts.argos` | Package metadata (`2.0.0`), dependencies, `templates/*.html` & `static/*` package-data. |
| `Dockerfile` | `CMD ["python", "-m", "argos.main"]` | Multi-arch (`amd64`/`arm64`) `python:3.12-slim` image build with Patchright Chromium. Requires `README.md` in build context. |
| `.github/workflows/docker-publish.yml` | `build-and-push` | Builds & pushes `ghcr.io/awdball/argos` on `main` and `v*.*.*` tags. |
| `src/argos/__init__.py` | `__version__` | Package version string (`"2.0.0"`). |
| `src/argos/config.py` | `Settings`, `get_settings()` | Pydantic `BaseSettings` reading `.env` / environment variables (`SEARXNG_URL`, `ARGOS_API_KEY`, etc.). |
| `src/argos/models.py` | `User`, `WatchItem`, `PriceBenchmark`, `Listing`, `FeedbackEvent`, `ProviderGap`, `ProviderRunState`, `ApiUsageLog`, `HermesActivity`, `utcnow()` | SQLAlchemy 2.0 ORM definitions using naive UTC datetimes (`utcnow()`). |
| `src/argos/db.py` | `configure_db()`, `init_db()`, `ensure_schema_migrations()`, `ensure_default_admin()`, `get_session()`, `check_db_health()` | Engine binding (`StaticPool` for in-memory SQLite), additive `ALTER TABLE` column migrations, scrypt password hashing, session scope. |
| `src/argos/geo.py` | `haversine_miles()`, `recommended_radius_miles()`, `settings_for_user()` | Great-circle distance, `<$200 -> 20`, `$200–$499 -> 40`, `$500+ -> 60` radius tiers, and per-user locale overrides. |
| `src/argos/ollama_client.py` | `strip_thinking()`, `extract_json_object()`, `chat_json()` | Calls `{OLLAMA_BASE_URL}/chat/completions`, strips `<think>...</think>` blocks, extracts JSON safely. |
| `src/argos/image_fetcher.py` | `is_valid_candidate_url()`, `score_image_candidate()`, `fetch_product_image()`, `fallback_svg_for_category()` | Relevance-scored retail/SearXNG/DDGS image discovery + HTTPS verification (`<= 1 MB`) + category SVG fallback. |
| `src/argos/inductor.py` | `induct_item()`, `reinduct_item()`, `upsert_provider_gap()` | 4-stage research pipeline (`deal` mode) + direct URL stock inspection (`in_stock` mode) outside DB transactions. |
| `src/argos/scoring.py` | `evaluate_listing()`, `vet_deal_with_ai()`, `should_notify()`, `EvaluationResult` | Scam/negative/token/radius/bundle/landed-cost/stock scoring, optional AI sanity check, and zero-dup/restock/price-drop rules. |
| `src/argos/scheduler.py` | `SchedulerService`, `run_item_scan_now()`, `run_provider_for_item()`, `ingest_external_listing()`, `apply_listing_feedback()`, `build_close_to_target_digest()` | 60s async tick scheduler, provider execution, external ingest, dedup persistence, `out_of_stock` resets, and quiesce transitions. |
| `src/argos/telegram_bot.py` | `ArgosTelegramBot`, `format_induction_card()`, `format_deal_alert()`, `deal_quiesce_keyboard()` | `python-telegram-bot` v21 polling, `/add`/`/stock`/`/list`/`/info`/`/check`/`/hot`/`/pause`/`/resume`/`/archive`/`/reinduct`/`/digest`/`/gaps`/`/providers`, inline Quiesce callbacks. |
| `src/argos/companion.py` | `build_dashboard_payload()`, `build_item_companion_view()` | Computes best retail, viable 2nd-hand deals, retailer price/gap matrix, cadence schedules, and Hermes telemetry. |
| `src/argos/api.py` | `create_app()` | FastAPI lifespan, bearer/header API key + user auth middleware, `/static` mount, REST routes, Jinja2 HTML bootstrap. |
| `src/argos/main.py` | `run()` | Uvicorn runner on `0.0.0.0:$PORT`. |
| `src/argos/providers/base.py` | `BaseProvider`, `ProviderCapabilities`, `RawListing`, `ProviderResult` | Abstract plugin contract. |
| `src/argos/providers/registry.py` | `register_provider()`, `load_all_providers()`, `get_provider()`, `default_active_providers()`, `list_providers()` | Auto-discovers and registers all 14 built-in providers. |
| `src/argos/providers/web_search.py` | `search_web()`, `search_searxng()`, `fetch_urls_exa()` | Search routing (`SerpApi` if keyed -> `SearXNG` -> `mcp.exa.ai` / `search.parallel.ai` -> `ddgs`). |
| `src/argos/providers/link_resolver.py` | `is_intermediary_domain()`, `clean_retailer_url()`, `resolve_and_validate_url()` | Unwraps affiliate/deal-aggregator intermediaries to verified direct retailer URLs. |
| `src/argos/providers/browser_utils.py` | `BROWSER_LOCK`, `fetch_html_curl_cffi()`, `launch_stealth_chromium()` | Shared Playwright/Patchright mutex and `curl_cffi` TLS-impersonating fetcher. |
| `src/argos/providers/stock_page.py` | `StockPageProvider`, `parse_stock_page()`, `fetch_stock_page()` | Direct product URL monitor (BigCommerce `BCData`, JSON-LD, Shopify/meta, scoped Microdata & add-to-cart forms). |
| `src/argos/providers/craigslist.py` | `CraigslistProvider`, `parse_craigslist_html()` | Scrapes `/search/sss` + `ItemList` JSON-LD coordinates; calculates distance via Haversine. |
| `src/argos/providers/ebay.py` | `EbayProvider` | Official eBay Browse API (`price + shipping`). Dormant without `EBAY_CLIENT_ID`/`EBAY_CLIENT_SECRET`. |
| `src/argos/providers/facebook_browser.py` | `FacebookBrowserProvider` | Serialized Patchright browser search for Facebook Marketplace local listings. |
| `src/argos/providers/bestbuy_browser.py` / `costco_browser.py` | `BestBuyBrowserProvider`, `CostcoBrowserProvider` | Serialized Patchright retail browser providers. |
| `src/argos/providers/autozone.py` / `homedepot.py` | `AutoZoneProvider`, `HomeDepotProvider` | Search-index feed providers for AutoZone and Home Depot (`$0.00` cost, gap-logged when unavailable). |
| `src/argos/providers/holley_refurb.py` / `salterracing.py` | `HolleyRefurbProvider`, `SalterRacingProvider` | Dedicated enthusiast/performance retailer scrapers. |
| `src/argos/providers/reddit_classifieds.py` | `RedditClassifiedsProvider` | Searches Reddit classified/hobby swap posts (`r/hardwareswap`, etc.). |
| `src/argos/providers/slickdeals.py` / `woot.py` | `SlickdealsProvider`, `WootProvider` | Aggregator RSS (`slickdeals`) and Woot API / deal HTML feeds. |
| `src/argos/providers/universal_retail.py` | `UniversalRetailProvider`, `extract_product_metadata()` | Searches trusted retail domains, resolves intermediaries, extracts `schema.org/Product` JSON-LD/OpenGraph/price snippets; emits `gaps` on blocks. |
| `src/argos/templates/dashboard.html` | Companion SPA shell | Zero-CDN HTML template with `<meta name="color-scheme">`, accessible `tablist`, native `<dialog closedby="any">` modals, and safe JSON bootstrap. |
| `src/argos/static/app.css` | Theme & layout tokens | `light-dark()` + `prefers-color-scheme` fallback, `@container` responsive tables, `dialog:modal` scroll containment, `:user-invalid` validation styles. |
| `src/argos/static/app.js` | Safe DOM SPA controller | Pure DOM creation via `textContent` + `safeHref()` (zero untrusted `innerHTML`), watch-mode radio toggle, family switcher, Safari `closedBy` fallback. |
| `tests/*.py` | `test_api.py`, `test_stock_watch.py`, `test_phase1_users.py`, etc. | Offline unit & FastAPI `TestClient` suite using SQLite. |

---

## 2. Database Schema & Critical Transaction Invariants

### Tables (`src/argos/models.py`)
1. `users`: Family accounts (`username`, `display_name`, `password_hash`, `api_token`, `is_admin`, `home_postal`, `home_lat`, `home_lon`, `craigslist_site`, `facebook_city_slug`, `telegram_chat_id`).
2. `watch_items`: Core watch config (`user_id`, `watch_mode`, `watch_url`, `last_stock_state`, pricing targets, `bundle_components`, `trusted_retailers`, `active_providers`, `radius_miles`, `is_hot`, `status`, plus `image_url`, `image_data` (`LargeBinary`), `image_mime`).
3. `price_benchmarks`: Historical/observed new & used prices recorded during induction or manual benchmark posts.
4. `listings`: Unique constraint `uq_listing_item_provider_ext` on `(watch_item_id, provider, external_id)`. Stores `price_usd`, `shipping_usd`, `landed_cost_usd`, `distance_miles`, `matched_bundle`, `deal_score`, `state`, `last_notified_price_usd`, `snooze_until`, `telegram_message_id`.
5. `feedback_events`: Audit trail of Telegram/UI quiesce and purchase actions.
6. `provider_gaps`: Unique `domain` tracking uncommon or anti-bot blocked retailers (`occurrences`, `status`: `open` | `resolved` | `waf_blocked`).
7. `provider_run_state`: Unique `(watch_item_id, provider)` tracking `last_run_at`, `last_status`, `items_found`, `new_alerts`.
8. `api_usage_log`: Unique `(provider, period_month)` tracking monthly metered calls & cost.
9. `hermes_activities`: Tracks running/completed Hermes agent tasks (`operation`, `status`, `detail`, `target_domain`, `duration_seconds`).

### Critical Invariants
* **No Long Transactions (PostgreSQL 60s Idle Timeout):** NEVER hold `get_session()` open across `await` calls (`search_web`, `httpx`, `fetch_product_image`, `fetch_stock_page`, `chat_json`, or `send_message`). Perform all network/LLM I/O first, then open short `with get_session() as session:` blocks solely for reads/commits.
* **Cross-Dialect Naive UTC:** Always use `utcnow()` (`datetime.now(timezone.utc).replace(tzinfo=None)`) so timestamps compare identically under SQLite (which strips tzinfo) and PostgreSQL.
* **Additive Migrations:** Any new column added to an existing table MUST be mirrored in `ensure_schema_migrations(engine)` in `src/argos/db.py` (with `BYTEA` vs `BLOB` dialect handling).
* **Python 3.10+ Compatibility:** Keep source compatible with Python 3.10 (`timezone.utc`, `Optional`/`List`/`Dict` typing) while building containers on `python:3.12-slim`.

---

## 3. Provider Plugin Specification

To add a new marketplace or retailer plugin:
1. Subclass `BaseProvider` in `src/argos/providers/<name>.py`, set `capabilities = ProviderCapabilities(...)`, and decorate with `@register_provider`.
2. Implement `is_configured(self, settings: Settings) -> bool` (return `False` if required credentials are blank) and `async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult`.
3. Return `RawListing` objects (setting `market_type="retail"` or `"secondhand"`) and optionally `gaps` dicts (`domain`, `retailer_name`, `recommended_by`, `reason`, `sample_item`).
4. Import the module in `load_all_providers()` inside `src/argos/providers/registry.py`.
5. Note: `scheduler.py` caps intervals with `min(1440, max(1, interval))`, enforcing at least one check per 24h on every active configured provider, and skips `stock_page` automatically when `watch_url` is blank.

---

## 4. API & Frontend Invariants

* **Zero Untrusted `innerHTML`:** `app.js` must construct scraped/external strings strictly via `textContent` and validate links via `safeHref()` (`http:` / `https:` only).
* **JSON Bootstrap Escaping:** `api.py` escapes `<`, `>`, `&` to `\u003c`, `\u003e`, `\u0026` before embedding `initial_json` into `dashboard.html`.
* **Modern Web Guidance Compliance:** Preserve `<meta name="color-scheme" content="light dark">` + `:root` `light-dark()` tokens, native `<dialog closedby="any">` opened via `showModal()` with `overscroll-behavior: contain` and Safari outside-click fallback, `role="tablist"` / `role="tabpanel"` initial `hidden` attributes, `@container` responsive tables, `:user-invalid` post-interaction form validation with `aria-invalid` syncing, and `fetchpriority="high"` on first 2 cards / `loading="lazy"` on subsequent cards.
* **Image Refresh Filtering:** `refresh_item_image()` excludes `ignored`, `quiesced_*`, non-`new`, and rejection-flagged listings before passing `retail_urls` to `fetch_product_image()`.
* **Benchmark Noise Filtering:** `companion.py` filters `new` benchmarks below `25%` of `retail_baseline_usd` (when baseline >= `$50`) so snippet discount text (e.g. `"save $64"`) is not displayed as a retailer price.

---

## 5. Build, Test & Release Playbook

1. Run offline tests before every commit:
   ```sh
   .venv/bin/pytest -v
   ```
   *(All unit tests pass offline; pass `fetch_image=False` or monkeypatch `fetch_stock_page` in test induction payloads to avoid network calls.)*
2. **Docker Build Context Rule:** `pyproject.toml` references `readme = "README.md"` and `Dockerfile` executes `COPY pyproject.toml README.md ./`. **Do NOT** add `README.md` to `.dockerignore`.
3. Commit and push to `main` (and tag `vX.Y.Z` for releases). `.github/workflows/docker-publish.yml` publishes `ghcr.io/awdball/argos:latest` for `linux/amd64,linux/arm64`.

---

## 6. Security Invariants (`Awdball/argos` is PUBLIC)

* NEVER commit tokens, passwords, chat IDs, `.env` files, `.db` files, or private homelab LAN IPs/secrets into `Awdball/argos`.
* All runtime secrets belong strictly in external environment variables or an out-of-band Kubernetes Secret.

---

## 7. Argos v2 Architecture Additions (`2.0.0`)

* **Web vs. Worker Role Split (`ARGOS_ROLE=web|worker|all`):** `argos-web` serves the compiled React/TypeScript/Vite SPA (`frontend/` -> `src/argos/static/dist/`), FastAPI REST endpoints, and live SSE (`/api/events`), while `argos-worker` runs background induction queue processing (`research_status="queued"`), Playwright/provider scans, and Telegram polling.
* **Authentication, Invites & Email-Free Recovery (`src/argos/auth.py`):** Admin-issued invite tokens (`/invite/<token>`) let friends/family register with username/password + ZIP code and receive 8 one-time hashed recovery codes (`POST /api/auth/recover`). Admins can also issue single-use 15-minute password reset links (`/reset/<token>`). Set `ARGOS_REQUIRE_AUTH=true` in production deployments behind Cloudflare Zero Trust Access.
* **Wishlists & Anti-Spoiler Claims:** `WatchItem` supports `is_wishlisted`, `wishlist_visibility` (`private`, `circle`, `selected_users`, `all_users`), `WishlistShare`, `WatchItemShare`, and `WishlistClaim`. **Critical invariant:** claim status (`is_claimed`, `"Already claimed"`) is strictly omitted from all owner endpoints (`/api/items`, `/api/dashboard`, `mine` wishlist) and third-party buyers never see the claimer's identity.
* **Cross-Browser WebExtension (`extension/`):** MV3 clipper (`extension/build.py`) generates Chrome, Firefox, and Safari bundles posting directly to `POST /api/extension/clip`.

---

## 8. Execution Tiers: Scripted vs. Local AI vs. Frontier Models

* **Scripted / Deterministic (Always-On):** `argos-worker` scheduler (`scheduler.py`), all 14 built-in providers (including `ebay` shipping + `NORTH_AMERICA`, `stock_page`, `reddit_classifieds`, `universal_retail`, `vendor_verifier`), `scoring.py` hard rules, and Hermes cron scripts (`/opt/data/scripts/run_all_retail_scrapers.py`) execute with zero LLM calls.
* **Local AI (`Ollama`):** Used only for `induct_item()` / `reinduct_item()` (`inductor.py`, fallback `_fallback_research_plan()`) and `vet_deal_with_ai()` (`scoring.py`, 15s timeout; normal deals fail open, `>55%` steep outliers require explicit pass).
* **Frontier Models (Hermes / Antigravity):** Out-of-band only — diagnosing escalated `provider_gaps`, authoring standalone `/opt/data/scripts/*.py` scrapers, and updating Argos parsers/tests. Never in the per-scan runtime loop.

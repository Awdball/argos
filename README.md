# Argos

**A pluggable second-hand, first-hand, and direct in-stock intelligence engine (`v2.0.0`) with 4-stage AI-assisted item induction, family multi-user wishlists, a visual companion web app, and interactive Telegram alerts.**

Argos watches arbitrary products (automotive parts, tools, firearms/outdoor gear, electronics, home goods) across local secondhand marketplaces, national marketplaces, trusted retailers, and direct out-of-stock product URLs.

```bash
# Single multi-arch container — state persists in PostgreSQL (or SQLite for local testing)
docker run -d --name argos \
  -p 8080:8080 \
  -e DATABASE_URL="postgresql+psycopg://argos:password@postgres:5432/argos" \
  -e SEARXNG_URL="http://searxng:8080" \
  -e TELEGRAM_BOT_TOKEN="your-bot-token" \
  -e TELEGRAM_CHAT_ID="your-chat-id" \
  ghcr.io/awdball/argos:latest
```

---

## Table of Contents

- [What Argos Does](#what-argos-does)
- [Architecture](#architecture)
- [Local LLM (Ollama) vs. Deterministic Responsibilities](#local-llm-ollama-vs-deterministic-responsibilities)
- [How It Works Under the Hood](#how-it-works-under-the-hood)
- [Watch Modes: Deal Hunter vs. In-Stock Monitor](#watch-modes-deal-hunter-vs-in-stock-monitor)
- [Family Accounts & Per-User Locales](#family-accounts--per-user-locales)
- [Alert-State & Quiesce Semantics](#alert-state--quiesce-semantics)
- [Dynamic Geo-Radius & Check Cadence](#dynamic-geo-radius--check-cadence)
- [Telegram Bot Commands](#telegram-bot-commands)
- [Quick Start](#quick-start)
- [Configuration Reference](#configuration-reference)
- [REST API Reference](#rest-api-reference)
- [Writing a Custom Provider Plugin](#writing-a-custom-provider-plugin)
- [Project Layout, Testing & Releasing](#project-layout-testing--releasing)

---

## What Argos Does

* **Dual Watch Modes (`deal` & `in_stock`):**
  * **Deal Hunter (`deal`):** Conducts 4-stage web, sold-comp, forum/Reddit, and local Craigslist research before synthesizing clean search queries, required token groups, negative keywords, bundle allowances, and new/used target prices.
  * **In-Stock Monitor (`in_stock`):** Watches any direct product page URL (`stock_page` provider) every 5–15 minutes at zero API cost and sends a `🟢 BACK IN STOCK` Telegram alert as soon as availability transitions from out-of-stock to in-stock (with optional max price cap).
* **Family Multi-User Accounts & Custom Locales:** Supports per-user accounts (`users` table) with isolated wishlists, bearer/header API tokens, personal Telegram chat IDs, and per-user `home_postal` / `home_lat` / `home_lon` / `craigslist_site` / `facebook_city_slug`.
* **Relevance-Scored Product Photo Caching:** Discovers product imagery via verified live retailer pages, SearXNG image search, and `ddgs`, scores candidates by title/URL relevance while blocking spam/rejected-listing thumbnails, verifies bytes (`<= 1 MB`), and falls back cleanly to a category SVG emblem.
* **Bundle / Kit Intelligence:** Optional `bundle_components` dynamically raise the effective deal target when companion add-on components appear in a listing title or description.
* **14 Built-In Providers (Zero-Cost First):** Includes `stock_page`, `craigslist`, `reddit_classifieds`, `slickdeals`, `woot`, `autozone`, `homedepot`, `holley_refurb`, `salterracing`, `universal_retail` (`httpx` + `curl_cffi` + SearXNG/Exa/SerpApi + Patchright Chromium), `facebook_browser`, `bestbuy_browser`, `costco_browser`, and official `ebay` Browse API.
* **Interactive Quiesce & Scrape Feedback Loop:** Telegram inline buttons and web UI controls record `Not Good Enough`, `Too Far`, `Good Deal, Bad Timing`, `Wrong Item`, `Expired / OOS`, `False Positive`, `Scrape Issue`, or `Bought / Archive`.
* **Provider Gap Tracking & Hermes Integration:** Logs bot-blocked (`403`/`429`/`503`) sites, unstructured retail pages, and uncommon forum-recommended specialty shops into `provider_gaps` and tracks live Hermes agent operations via `/api/hermes/activity`.

---


* **Invite-Only Multi-User Accounts & Email-Free Recovery:** Issue single/multi-use invite links (`/invite/<token>`); users receive one-time recovery codes on registration plus admin 15-minute reset links (`/reset/<token>`)—no SMTP required.
* **Private & Shared Wishlists with Anti-Spoiler Gift Claims:** Share specific wishlist items or your whole circle with friends and family, complete with live deal/price research and anonymous `"Already claimed"` purchase markers hidden from the recipient.
* **React + TypeScript SPA & Split Web/Worker Runtime:** Fast web UI (`ARGOS_ROLE=web`) with instant background item research (`ARGOS_ROLE=worker`) and live Server-Sent Events (`/api/events`).
* **Cross-Browser WebExtension (`extension/`):** Save products from Chrome, Firefox, and Safari via toolbar popup or right-click menu.

---

## Architecture

```mermaid
flowchart LR
    User["User / Family Member<br/>(Web UI / Telegram)"] --> API["FastAPI + Companion UI<br/>(api.py, companion.py)"]
    User --> Bot["Telegram Bot<br/>(telegram_bot.py)"]
    Hermes["Hermes Agent<br/>(Gap Resolver Cron)"] --> API

    API --> Inductor["4-Stage Inductor<br/>(inductor.py)"]
    Bot --> Inductor
    Inductor --> WebSearch["SearXNG / Exa / SerpApi / DDGS<br/>(web_search.py)"]
    Inductor --> ImgFetch["Scored Image Fetcher<br/>(image_fetcher.py)"]
    Inductor --> Ollama["Ollama LLM<br/>(ollama_client.py)"]

    Sched["Background Scheduler<br/>(scheduler.py)"] --> Registry["Provider Registry (14)<br/>(providers/registry.py)"]
    Registry --> SP["stock_page (In-Stock)"]
    Registry --> CL["craigslist / reddit_classifieds"]
    Registry --> EB["ebay (Browse API)"]
    Registry --> BR["facebook / bestbuy / costco_browser"]
    Registry --> RT["autozone / homedepot / holley_refurb / salterracing"]
    Registry --> AG["universal_retail / slickdeals / woot"]

    Sched --> Scoring["Scoring & Dedup<br/>(scoring.py)"]
    Scoring --> DB[("PostgreSQL / SQLite<br/>(models.py, db.py)")]
    API --> DB
    Bot --> DB
    Inductor --> DB
    Scoring --> Bot
```

---

## Local LLM (`Ollama`) vs. Deterministic Responsibilities

Argos is designed so **background monitoring never stalls if your local LLM is busy or offline**. Only two narrow cognitive steps in `deal` mode call Ollama (`OLLAMA_BASE_URL` / `OLLAMA_MODEL`, default `qwen3.8:27b`), and both have deterministic fallbacks:

### Handled by Local LLM (`Ollama`)

| Task | Module & Function | Why LLM Is Used | Fallback If Ollama Is Offline / Slow |
| :--- | :--- | :--- | :--- |
| **1. Staged Item Induction** | `inductor.py` -> `_stage1`..`_stage4` + `chat_json()` | Validates canonical model/SKU, classifies sector, synthesizes `search_queries`, `required_tokens` (`a\|b` synonyms), `negative_keywords`, `bundle_components`, MSRP/new/used targets, and sector-verified `trusted_retailers`. | Falls back to `_fallback_research_plan()` (regex tokenization + median price calculation) — or skips Ollama entirely when `override_payload` is supplied or `watch_mode="in_stock"`. |
| **2. Optional Deal Sanity Vet** | `scoring.py` -> `vet_deal_with_ai()` (`15s` timeout) | Last-mile check on `deal` candidates that passed hard filters (and rejects unverified >55% steep MSRP outliers if LLM times out). | Normal deals fail open (`True`) on timeout; steep outliers (>55% below baseline) require explicit AI confirmation. Skipped for `stock_page` / `in_stock` watches. |

*(Outside Argos's core Python process, **Hermes Agent** runs scheduled `argos-gap-resolver` sweeps via `GET /api/provider-gaps`, `POST /api/ingest`, and `POST /api/hermes/activity`.)*

### Handled Deterministically (Zero LLM Required)

| Subsystem | Module(s) | What It Does Without an LLM |
| :--- | :--- | :--- |
| **All 14 Providers & Direct Stock Polling** | `scheduler.py`, `providers/*.py` | Runs `stock_page`, Craigslist, eBay, Patchright browsers, AutoZone, Home Depot, Holley Refurb, Salter Racing, Reddit Classifieds, Slickdeals, Woot, and Universal Retail. |
| **Hard Filtering, Bundle Math & Scoring** | `scoring.py`, `geo.py` | Computes `landed_cost_usd = price + shipping`, rejects scam/junk/expired/OOS listings, enforces `required_tokens` and `negative_keywords`, adds `bundle_components` allowances, and checks Haversine distance against `radius_miles`. |
| **Dedup, Quiesce & Stock Re-Alerting** | `models.py`, `scoring.py`, `scheduler.py` | Deduplicates on `(watch_item_id, provider, external_id)`, manages all `quiesced_*` and `out_of_stock` state transitions, and re-alerts on `>= 10%` drops or restocks. |
| **Product Image Fetching & Caching** | `image_fetcher.py` | Probes non-rejected retail URLs, SearXNG image search, and `ddgs`, scores candidates by title/URL match, blocks spam domains, verifies image bytes (`<= 1 MB`), and generates category SVGs. |
| **Telegram Bot & Companion Web UI** | `telegram_bot.py`, `companion.py`, `api.py`, `static/*` | Handles `/add`, `/stock`, `/check`, `/reinduct`, `/digest`, inline Quiesce callbacks, multi-user login/tokens, `historical_best_retail`, `target_gap`, `hermes_activities` log, and the 5-theme dashboard. |

---

## How It Works Under the Hood

1. **Staged Induction (`inductor.py`):**
   * **Deal mode (`watch_mode="deal"`):** Stage 1 validates the canonical product/SKU against web evidence (`SerpApi` -> `SearXNG` -> `Exa`/`Parallel` -> `ddgs`); Stage 2 classifies the industry sector; Stage 3 researches live street pricing, local Craigslist comps, and MSRP baselines while protecting against accessory outlier prices; Stage 4 discovers and probes sector-specific trusted retailers. Also supports non-destructive `reinduct_item()` / `POST /api/items/reinduct-all`.
   * **In-stock mode (`watch_mode="in_stock"`):** Fetches `watch_url` directly via `fetch_stock_page()`, extracts product title, price, `og:image`/Microdata photo, and initial stock state (`in_stock` / `out_of_stock`), and binds `active_providers=["stock_page"]`.
2. **Scoring & Filtering (`scoring.py`):**
   * Computes `landed_cost_usd = price_usd + shipping_usd` (applying trusted retailer `promo_pct` coupon discounts when configured).
   * Rejects placeholder scam prices (`<= $1`, `123`, `1234`, `12345`, `9999`, `99999`), universal junk terms (`wtb`, `box only`, `parts only`, `broken`, `core only`), item `negative_keywords`, missing `required_tokens` (`a|b` synonym groups), and listings beyond `radius_miles * 1.15`.
   * In `in_stock` mode, `stock_page` bypasses discount/token requirements and alerts as soon as the watched URL is in stock (subject to optional `new_deal_target_usd` max price cap).
3. **Deduplication & Gap Logging (`scheduler.py`):**
   * Upserts every evaluated candidate under unique key `(watch_item_id, provider, external_id)`.
   * Records anti-bot rejections (`403`/`429`/`503`) or unstructured retail pages into `provider_gaps`, and auto-resolves open gaps when a valid priced listing is later ingested.

---

## Watch Modes: Deal Hunter vs. In-Stock Monitor

* **Web UI (`+ Add Watch Item`):** Choose **Deal Hunter** (plain-English item research) or **In-Stock Monitor** (direct `http(s)://` product URL + optional custom name & optional max price cap). Cards and detail modals display live `IN STOCK` / `Out of Stock` status badges and allow switching modes or editing `watch_url`.
* **Stock Parsing (`providers/stock_page.py`):** Checks structured signals in priority order — BigCommerce `BCData` (`product_attributes.instock`), `schema.org/Product` JSON-LD `offers.availability`, `product:availability` / `og:availability` meta tags, carousel-excluded Microdata (`itemprop="availability"`), and scoped product add-to-cart / WooCommerce containers — so related-product carousels do not trigger false in-stock alerts.
* **Restock Cycle:** Alert fired on `out_of_stock -> in_stock` (`🟢 BACK IN STOCK`); stays silent while continuously in stock; resets listing state to `out_of_stock` if it sells out again so the next restock alerts fresh.

---

## Family Accounts & Per-User Locales

* **Database (`users` table):** Each user has a unique `username`, `display_name`, scrypt password hash, `api_token` (`Bearer` or `X-API-Key`), optional `telegram_chat_id`, and independent secondhand locale (`home_postal`, `home_lat`, `home_lon`, `craigslist_site`, `facebook_city_slug`).
* **Scheduler & Inductor Isolation:** Both `induct_item()` and `run_provider_for_item()` apply `settings_for_user(settings, item.owner)` so Craigslist radius/distances and Facebook Marketplace city slugs resolve relative to that watch owner's home location.
* **Dashboard Filter:** Filter the watch grid by family member (`All Family` or individual account) and manage accounts/locales via the **Account** modal.

---

## Alert-State & Quiesce Semantics

Every tracked listing maintains an explicit `state` checked by `should_notify()` before any alert is sent:

| Listing State | Set By | Re-Alert Behavior |
| :--- | :--- | :--- |
| `new` | Evaluator passed target | Alerts immediately (`new_deal` or `back_in_stock`), then transitions to `notified`. |
| `ignored` | Below score / rejected | Silent unless price drops into target & passes filters. |
| `out_of_stock` | `stock_page` confirmed OOS | Silent while OOS; **re-alerts (`back_in_stock`) as soon as product returns in stock**. |
| `notified` | Alert delivered | Silent unless landed price drops by `>= 10%` (`PRICE_DROP_REALERT_PCT`) or item cycles OOS -> In-Stock. |
| `quiesced_price` | `💸 Not Good Enough` | Muted at notified price; **re-alerts only on `>= 10%` price drop**. |
| `quiesced_distance` | `📍 Too Far` | Permanently suppressed regardless of price changes. |
| `quiesced_timing` | `⏳ Good Deal, Bad Timing` | Snoozed for `TIMING_SNOOZE_DAYS` (default `14` days) without altering price targets; eligible after snooze expires. |
| `quiesced_wrong_item` | `🚫 Wrong Item` | Permanently suppressed regardless of price changes. |
| `quiesced_expired` | `⌛ Expired / OOS` | Permanently suppressed as expired/sold. |
| `quiesced_false_positive` | `🚩 False Positive` | Permanently suppressed (excluded from live/image feeds). |
| `bought` | `✅ Bought / Archive` | Marks listing `bought` and archives the parent `WatchItem` (`status = "archived"`). |

*(The `🛠️ Scrape Issue / Bad Price` Telegram button and `POST /api/items/{id}/retailer-feedback` reopen or log a `ProviderGap` without deleting valid watches.)*

---

## Dynamic Geo-Radius & Check Cadence

Local search radius scales from each user's home location (`HOME_POSTAL`, `HOME_LAT`, `HOME_LON`) based on `retail_baseline_usd`:

* **Under `$200` (or unknown):** `RADIUS_BASE_MILES` (`20 mi` = 15 mi + 5 mi buffer)
* **`$200` to `$499.99`:** `RADIUS_MID_MILES` (`40 mi`)
* **`$500+`:** `RADIUS_HIGH_MILES` (`60 mi`)

All intervals are clamped by `effective_interval_minutes()` to `[1, 1440]` minutes (at least once every 24 hours):

| Provider | Market Type | Auth Required | Normal Cadence | HOT Cadence | Cost / Call |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `stock_page` | Retail (direct URL) | None (`watch_url` required) | `15m` | `5m` | `$0.00` |
| `autozone` | Retail (search-index feed) | None | `5m` | `1m` | `$0.00` |
| `homedepot` | Retail (search-index feed) | None | `5m` | `1m` | `$0.00` |
| `craigslist` | Secondhand (geo) | None | `60m` | `20m` | `$0.00` |
| `ebay` | Secondhand / New (shipping) | `EBAY_CLIENT_ID` + `EBAY_CLIENT_SECRET` (Sandbox auto-detected) | `60m` | `20m` | `$0.00` |
| `reddit_classifieds` | Secondhand (shipping) | None | `120m` | `45m` | `$0.00` |
| `facebook_browser` | Secondhand (geo, Patchright) | None (`ENABLE_FACEBOOK_BROWSER`) | `180m` | `60m` | `$0.00` |
| `slickdeals` | Aggregator | None | `180m` | `60m` | `$0.00` |
| `holley_refurb` | Retail | None | `240m` | `60m` | `$0.00` |
| `salterracing` | Retail (`curl_cffi`) | None | `300m` | `60m` | `$0.00` |
| `woot` | Retail | Optional `WOOT_API_KEY` | `360m` | `120m` | `$0.00` |
| `bestbuy_browser` | Retail (Patchright) | None (`ENABLE_BESTBUY_BROWSER`) | `360m` | `90m` | `$0.00` |
| `costco_browser` | Retail (Patchright) | None (`ENABLE_COSTCO_BROWSER`) | `360m` | `90m` | `$0.00` |
| `universal_retail` | Retail (Search + JSON-LD + Exa/SearXNG) | None | `720m` | `240m` | `$0.00` |

---

## Telegram Bot Commands

Send commands directly to your configured bot (`@awdargos_bot`):

* `/add [--hot] <item>` — Research & induct a new deal watch with inline Activate / Hot / Cancel buttons
* `/stock [--hot] <https://url> [optional name]` — Add & immediately activate a direct product-page in-stock watch
* `/list` — Summary of all watched items & targets
* `/info <id>` — Detailed watch targets & 5 most recent discovered listings
* `/check <id>` — Immediately trigger all active providers for item `<id>`
* `/hot <id>` — Toggle standard vs. HOT cadence
* `/pause <id>`, `/resume <id>`, `/archive <id>` — Manage watch lifecycle
* `/reinduct <id>` — Re-run staged price/retailer research on item `<id>`
* `/digest` — Show active watches with observed street prices close to target
* `/gaps` — List open `provider_gaps` needing custom scrapers
* `/providers`, `/status` — Show provider readiness, DB totals, and monthly metered spend

---

## Quick Start

### 1. Local Development (Python 3.10+ & SQLite)

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env
# Edit .env with optional TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID / OLLAMA_BASE_URL / SEARXNG_URL
python -m argos.main
```

Open `http://localhost:8080`.

### 2. Container Image

```bash
docker build -t argos:local .
docker run --rm -p 8080:8080 --env-file .env argos:local
```

### 3. Kubernetes

Deploy `ghcr.io/awdball/argos:latest` on port `8080` with `envFrom` referencing a Kubernetes `Secret` containing `DATABASE_URL` and optional tokens, `SEARXNG_URL=http://searxng:8080`, plus `readinessProbe` / `livenessProbe` targeting `GET /api/health`.

---

## Configuration Reference

| Variable | Default | Description |
| :--- | :--- | :--- |
| `DATABASE_URL` | `sqlite:///argos.db` | SQLAlchemy DB URL (use `postgresql+psycopg://...` in production). |
| `TELEGRAM_BOT_TOKEN` | `""` | Bot token from `@BotFather`. |
| `TELEGRAM_CHAT_ID` | `None` | Authorized Telegram numeric chat ID. |
| `OLLAMA_BASE_URL` | `http://ollama:11434/v1` | OpenAI-compatible inference base URL. |
| `OLLAMA_MODEL` | `qwen3.8:27b` | Model name used for induction and optional deal vetting. |
| `OLLAMA_TIMEOUT_SECONDS` | `90` | Request timeout for induction LLM calls. |
| `SEARXNG_URL` | `""` | In-cluster SearXNG base URL (e.g., `http://searxng:8080`) for zero-cost web & image search. |
| `SERPAPI_KEY` | `""` | Optional SerpApi key for retail search queries. |
| `HOME_POSTAL` | `"76227"` | Default ZIP code for local Craigslist searches. |
| `HOME_LAT` / `HOME_LON` | `33.2259` / `-96.9997` | Coordinates used for Haversine distance calculation. |
| `CRAIGSLIST_SITE` | `"dallas"` | Regional Craigslist subdomain. |
| `RADIUS_BASE_MILES` / `MID` / `HIGH` | `20` / `40` / `60` | Value-tiered local radius bounds (`<$200`, `$200–$499`, `$500+`). |
| `PRICE_DROP_REALERT_PCT` | `0.10` | Minimum price drop fraction (`10%`) required to re-alert. |
| `TIMING_SNOOZE_DAYS` | `14` | Snooze window for `Good Deal, Bad Timing` quiesce feedback. |
| `EBAY_CLIENT_ID` / `EBAY_CLIENT_SECRET` | `""` | Official eBay Browse API OAuth credentials (auto-detects `-SBX-` sandbox keys). |
| `EBAY_SANDBOX` | `None` | Optional explicit override (`true`/`false`) for eBay Sandbox vs. Production. |
| `WOOT_API_KEY` | `""` | Optional Woot Developer API key. |
| `KEEPA_API_KEY` | `""` | Reserved for Keepa Amazon price-history integration. |
| `ENABLE_FACEBOOK_BROWSER` / `BESTBUY` / `COSTCO` | `true` | Enable serialized Patchright Chromium browser providers. |
| `FACEBOOK_CITY_SLUG` | `"dallas"` | Marketplace city slug for `facebook_browser`. |
| `FACEBOOK_STORAGE_STATE_PATH` | `""` | Optional Playwright storage state JSON path for authenticated Facebook sessions. |
| `ARGOS_API_KEY` | `""` | Optional shared admin API key protecting mutating `/api/*` routes (alongside per-user `api_token`s). |
| `PORT` | `8080` | HTTP server listen port. |
| `ENABLE_TELEGRAM` | `true` | Enable Telegram polling and proactive alerts. |
| `ENABLE_SCHEDULER` | `true` | Enable the background cadence scheduler loop. |
| `SCHEDULER_TICK_SECONDS` | `60` | Scheduler wake-up interval in seconds. |
| `LOG_LEVEL` | `"INFO"` | Python logging level. |

---

## REST API Reference

| Method & Path | Description |
| :--- | :--- |
| `GET /` | Companion Web App HTML UI (bootstrapped with initial state). |
| `GET /api/health` | Database connectivity probe (`SELECT 1`), version, configured provider count, active watch count. |
| `GET /api/dashboard` | Unified companion payload (`?user_id=`): KPIs, enriched watches, cross-watch deals, providers, gaps, users, and Hermes activity. |
| `GET /api/me` / `POST /api/auth/login` | Inspect current authenticated user or log in with username/password or API token. |
| `GET /api/users` / `POST /api/users` / `PATCH /api/users/{user_id}` | List, create, and update family accounts and per-user locale settings. |
| `GET /api/items` | List watched items (`?user_id=`) with benchmarks and run states. |
| `POST /api/items/induct` | Induct a `deal` or `in_stock` item (`raw_request`, `watch_mode`, `watch_url`, `max_price_usd`, `custom_name`, `is_hot`, `auto_activate`, `notify_telegram`, `fetch_image`, `radius_miles`, `override_payload`). |
| `POST /api/items/induct-batch` | Batch-induct up to 50 items with optional duplicate skipping. |
| `PATCH /api/items/{id}` | Update targets, `watch_mode`, `watch_url`, radius, queries, required tokens, negative keywords, `is_hot`, `status`, or `active_providers`. |
| `DELETE /api/items/{id}` | Delete a watch item and cascade-remove its benchmarks and listings. |
| `POST /api/items/{id}/check` | Trigger an immediate scan across all configured providers for item `{id}`. |
| `POST /api/items/{id}/reinduct` / `POST /api/items/reinduct-all` | Re-run staged price/retailer research for one watch or all active watches without losing listing history. |
| `POST /api/items/{id}/benchmarks` | Record a manual price benchmark for watch item `{id}`. |
| `POST /api/items/{id}/retailer-feedback` | Remove a trusted domain (`remove`) or log/reopen a `ProviderGap` (`scrape_issue`). |
| `GET /api/items/{id}/image` | Serve cached product photo bytes (`200`), external redirect (`302`), or category SVG fallback. |
| `POST /api/items/{id}/refresh-image` | Re-fetch (filtering out rejected/ignored listings), cycle alternatives (`{"alternative": true}`), or override (`{"image_url": "..."}`) a watch photo. |
| `GET /api/listings` | Query evaluated listings (`?watch_item_id=&state=&limit=`). |
| `POST /api/listings/{id}/feedback` | Record quiesce/purchase action (`price`, `distance`, `timing`, `wrong`, `expired`, `false_positive`, `scrape_issue`, `bought`). |
| `POST /api/ingest` | Ingest an externally scraped listing (used by Hermes scrapers) for deterministic scoring & gated alerting. |
| `GET /api/digest` | Return active watches whose street prices are close to target. |
| `GET /api/providers` | List all 14 registered providers, capabilities, and current-month API usage. |
| `GET /api/provider-gaps` / `PATCH /api/provider-gaps/{id}` | List or update `open`, `resolved`, or `waf_blocked` retailer gaps. |
| `GET /api/hermes/status` / `POST /api/hermes/activity` | Read or update live Hermes operation status and task duration log. |
| `GET /api/stats` | Aggregate counts across watches, listings, alerts, and open gaps. |

---

## Writing a Custom Provider Plugin

1. Create `src/argos/providers/<retailer>.py`, subclass `BaseProvider`, define `capabilities = ProviderCapabilities(...)`, and decorate the class with `@register_provider`.
2. Import the module inside `load_all_providers()` in `src/argos/providers/registry.py`.
3. Add unit tests under `tests/` verifying HTML/API parsing and `ProviderResult` output.
4. Run `.venv/bin/pytest -v` and push to trigger the GHCR container build.

---

## Project Layout, Testing & Releasing

```text
argos/
├── .github/workflows/docker-publish.yml   # Multi-arch GHCR build (linux/amd64, linux/arm64)
├── Dockerfile                             # python:3.12-slim + Patchright Chromium runtime
├── pyproject.toml                         # Packaging & dependencies (v0.4.4)
├── AGENTS.md                              # Machine-readable architecture & engineering spec
├── src/argos/
│   ├── api.py                             # FastAPI routes, auth middleware & static mount
│   ├── companion.py                       # Companion read-model (retailer matrix, cadence, 2nd-hand feed)
│   ├── config.py                          # Pydantic BaseSettings
│   ├── db.py                              # Engine, sessions, default admin & ensure_schema_migrations()
│   ├── geo.py                             # Haversine distance, radius tiers & per-user locale overrides
│   ├── image_fetcher.py                   # Scored retail/SearXNG/DDGS image selection & SVG fallback
│   ├── inductor.py                        # 4-stage research pipeline, reinduct & direct stock induction
│   ├── main.py                            # Uvicorn entrypoint
│   ├── models.py                          # SQLAlchemy 2.0 ORM tables
│   ├── ollama_client.py                   # OpenAI-compatible Ollama JSON helper
│   ├── scheduler.py                       # Cadence loop, ingest, dedup, stock transitions & feedback
│   ├── scoring.py                         # Scam/junk/bundle/landed-cost/stock scoring & re-alert rules
│   ├── telegram_bot.py                    # @awdargos_bot commands & inline Quiesce cards
│   ├── providers/                         # 14 providers + base, registry, browser_utils, link_resolver, web_search
│   ├── static/                            # app.css, app.js (zero-bundler modern web UI)
│   └── templates/                         # dashboard.html
└── tests/                                 # Pytest unit & API integration suite
```

### Running Tests

```bash
.venv/bin/pytest -v
```

### Releasing

Push commits or semantic tags (`vX.Y.Z`) to `main`. GitHub Actions builds and publishes `ghcr.io/awdball/argos` (`latest`, semver, and commit SHA tags).

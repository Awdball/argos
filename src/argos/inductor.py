"""Item induction, live pricing/retailer research, and provider gap tracking."""

import logging
import re
import statistics
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from argos.config import Settings
from argos.db import get_session
from argos.geo import recommended_radius_miles, settings_for_user
from argos.image_fetcher import fetch_product_image
from argos.models import Listing, PriceBenchmark, ProviderGap, User, WatchItem, utcnow
from argos.providers.browser_utils import fetch_html_curl_cffi
from argos.providers.universal_retail import extract_product_metadata
from argos.ai_settings import ai_feature_scope
from argos.ollama_client import chat_json
from argos.providers.craigslist import parse_craigslist_html
from argos.providers.link_resolver import is_intermediary_domain, is_non_retail_source_url
from argos.providers.registry import default_active_providers, select_providers_for_item
from argos.providers.stock_page import fetch_stock_page
from argos.providers.web_search import search_web
from argos.specs import lookup_spec_cache, normalize_structured_spec, save_spec_cache

logger = logging.getLogger(__name__)

_COVERED_DOMAINS = {
    "craigslist.org",
    "ebay.com",
    "woot.com",
    "slickdeals.net",
    "facebook.com",
}

DEFAULT_RETAILERS_BY_CATEGORY: Dict[str, List[Dict[str, Any]]] = {
    "toys": [
        {"name": "Target", "domain": "target.com", "notes": "Major toy & LEGO retailer.", "uncommon": False},
        {"name": "Walmart", "domain": "walmart.com", "notes": "Major toy & LEGO retailer.", "uncommon": False},
        {"name": "Amazon", "domain": "amazon.com", "notes": "Major online toy retailer.", "uncommon": False},
    ],
    "general": [
        {"name": "Target", "domain": "target.com", "notes": "Core national retailer.", "uncommon": False},
        {"name": "Walmart", "domain": "walmart.com", "notes": "Core national retailer.", "uncommon": False},
        {"name": "Amazon", "domain": "amazon.com", "notes": "Core online retailer.", "uncommon": False},
    ],
    "electronics": [
        {"name": "Best Buy", "domain": "bestbuy.com", "notes": "Major electronics retailer.", "uncommon": False},
        {"name": "Target", "domain": "target.com", "notes": "Major consumer electronics retailer.", "uncommon": False},
        {"name": "Walmart", "domain": "walmart.com", "notes": "Major consumer electronics retailer.", "uncommon": False},
        {"name": "Amazon", "domain": "amazon.com", "notes": "Major online electronics retailer.", "uncommon": False},
    ],
    "gaming": [
        {"name": "Best Buy", "domain": "bestbuy.com", "notes": "Major gaming retailer.", "uncommon": False},
        {"name": "Target", "domain": "target.com", "notes": "Major gaming & toy retailer.", "uncommon": False},
        {"name": "Walmart", "domain": "walmart.com", "notes": "Major gaming retailer.", "uncommon": False},
        {"name": "Amazon", "domain": "amazon.com", "notes": "Major online gaming retailer.", "uncommon": False},
    ],
    "pc_gaming": [
        {"name": "Steam", "domain": "store.steampowered.com", "notes": "Official Steam PC storefront.", "uncommon": False},
        {"name": "Loaded", "domain": "loaded.com", "notes": "Trusted PC & Steam game key retailer.", "uncommon": False},
        {"name": "Humble Bundle", "domain": "humblebundle.com", "notes": "Authorized Steam key store.", "uncommon": False},
        {"name": "Fanatical", "domain": "fanatical.com", "notes": "Authorized Steam key store.", "uncommon": False},
        {"name": "Green Man Gaming", "domain": "greenmangaming.com", "notes": "Authorized Steam key store.", "uncommon": False},
    ],
}


def _merge_default_retailers(
    trusted_retailers: List[Any], category: str, item_text: str = ""
) -> List[Dict[str, Any]]:
    """Ensure curated category retailer targets (e.g., target.com, lego.com, loaded.com) are included."""
    merged: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for tr in trusted_retailers:
        if not isinstance(tr, dict):
            continue
        dom = str(tr.get("domain") or "").strip().lower().removeprefix("www.")
        if not dom or dom in seen or is_non_retail_source_url(dom):
            continue
        seen.add(dom)
        merged.append({**tr, "domain": dom})

    text_lc = (item_text or "").lower()
    is_pc_steam = any(k in text_lc for k in ("steam", "pc - dlc", "pc key", "cd key", "epic games", "gog"))
    if "lego" in text_lc and "lego.com" not in seen:
        seen.add("lego.com")
        merged.append({"name": "LEGO", "domain": "lego.com", "notes": "Official LEGO store.", "uncommon": False})
    if any(k in text_lc for k in ("lego", "toy", "nerf", "barbie", "hot wheels", "pokemon")) and "target.com" not in seen:
        seen.add("target.com")
        merged.append({"name": "Target", "domain": "target.com", "notes": "Major toy & LEGO retailer.", "uncommon": False})
    if is_pc_steam:
        for dom, name, notes in (
            ("store.steampowered.com", "Steam", "Official Steam PC storefront."),
            ("loaded.com", "Loaded", "Trusted PC & Steam game key retailer."),
            ("humblebundle.com", "Humble Bundle", "Authorized Steam key store."),
            ("fanatical.com", "Fanatical", "Authorized Steam key store."),
            ("greenmangaming.com", "Green Man Gaming", "Authorized Steam key store."),
        ):
            if dom not in seen:
                seen.add(dom)
                merged.append({"name": name, "domain": dom, "notes": notes, "uncommon": False})
        return merged

    for default_tr in DEFAULT_RETAILERS_BY_CATEGORY.get(category.lower(), []):
        dom = default_tr["domain"]
        if dom not in seen:
            seen.add(dom)
            merged.append(dict(default_tr))
    return merged


def upsert_provider_gap(
    session: Session,
    domain: str,
    retailer_name: str,
    recommended_by: str,
    reason: str,
    sample_item: str,
    reopen: bool = False,
) -> ProviderGap:
    """Create or increment a ProviderGap entry without duplicating domains."""
    clean_domain = (domain or "").strip().lower().removeprefix("www.")
    if not clean_domain:
        clean_domain = re.sub(r"[^a-z0-9.-]+", "", retailer_name.lower()) or "unknown"
    existing = session.scalar(select(ProviderGap).where(ProviderGap.domain == clean_domain))
    if existing:
        existing.occurrences += 1
        existing.last_seen_at = utcnow()
        if reopen:
            existing.status = "open"
            if sample_item:
                existing.sample_item = sample_item[:255]
        if reason and reason not in existing.reason:
            existing.reason = f"{existing.reason}; {reason}"[:500]
        return existing

    gap = ProviderGap(
        domain=clean_domain,
        retailer_name=retailer_name or clean_domain,
        recommended_by=recommended_by or "research",
        reason=reason[:500],
        sample_item=sample_item[:255],
        status="open",
        occurrences=1,
    )
    session.add(gap)
    return gap


def _extract_prices_from_text(text: str) -> List[float]:
    vals: List[float] = []
    for m in re.finditer(r"\$\s*([\d,]+(?:\.\d{1,2})?)", text or ""):
        try:
            v = float(m.group(1).replace(",", ""))
            if 5.0 <= v <= 50000.0:
                vals.append(v)
        except ValueError:
            continue
    return vals


def _clean_short_query(raw_request: str) -> str:
    cleaned = re.sub(r"\([^)]*\)", " ", raw_request)
    words = [w for w in re.split(r"\s+", cleaned.strip()) if w]
    stop = {"for", "with", "that", "includes", "and", "or", "the", "a", "an", "as", "well"}
    core = [w.strip(",.") for w in words if w.lower().strip(",.") not in stop]
    return " ".join(core[:5]) or raw_request[:60]


async def _probe_craigslist_sample(
    query: str, settings: Settings, radius_miles: int = 50
) -> List[dict[str, Any]]:
    url = (
        f"https://{settings.craigslist_site}.craigslist.org/search/sss"
        f"?postal={settings.home_postal}&search_distance={radius_miles}"
        f"&query={httpx.QueryParams({'q': query})['q']}"
    )
    try:
        async with httpx.AsyncClient(
            timeout=12.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
        ) as client:
            resp = await client.get(url)
            if resp.status_code != 200:
                return []
        listings = parse_craigslist_html(resp.text, settings)
        return [
            {
                "title": l.title,
                "price_usd": l.price_usd,
                "url": l.url,
                "location": l.location_text,
                "distance_miles": l.distance_miles,
            }
            for l in listings[:10]
            if l.price_usd and l.price_usd > 5.0
        ]
    except Exception as exc:
        logger.debug("Craigslist induction probe failed: %s", exc)
        return []


def _fallback_research_plan(
    raw_request: str,
    retail_hits: List[dict],
    used_hits: List[dict],
    cl_samples: List[dict],
) -> dict[str, Any]:
    short_q = _clean_short_query(raw_request)
    retail_prices: List[float] = []
    for h in retail_hits:
        retail_prices.extend(_extract_prices_from_text(f"{h.get('title', '')} {h.get('snippet', '')}"))
    used_prices: List[float] = []
    for h in used_hits:
        used_prices.extend(_extract_prices_from_text(f"{h.get('title', '')} {h.get('snippet', '')}"))
    for c in cl_samples:
        if c.get("price_usd"):
            used_prices.append(float(c["price_usd"]))

    if retail_prices:
        retail_baseline: Optional[float] = round(statistics.median(retail_prices), 2)
    elif used_prices:
        retail_baseline = round(statistics.median(used_prices) * 1.35, 2)
    else:
        retail_baseline = None

    new_target = round(retail_baseline * 0.85, 2) if retail_baseline is not None else None
    if used_prices and retail_baseline is not None:
        used_target: Optional[float] = round(min(retail_baseline * 0.65, statistics.median(used_prices) * 0.9), 2)
    elif used_prices:
        used_target = round(statistics.median(used_prices) * 0.9, 2)
    elif retail_baseline is not None:
        used_target = round(retail_baseline * 0.60, 2)
    else:
        used_target = None

    tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9]{2,}", short_q)[:3]]
    trusted = []
    seen_dom: set[str] = set()
    for h in retail_hits:
        u = h.get("url", "")
        dom = urlparse(u).netloc.lower().removeprefix("www.")
        if (
            dom
            and dom not in seen_dom
            and not is_non_retail_source_url(u)
            and not any(dom.endswith(c) for c in _COVERED_DOMAINS)
        ):
            seen_dom.add(dom)
            trusted.append({"name": dom, "domain": dom, "url": u, "notes": "Found via retail search", "uncommon": False})
        if len(trusted) >= 5:
            break

    return {
        "name": raw_request.strip()[:120],
        "category": "general",
        "search_queries": [short_q],
        "required_tokens": tokens,
        "negative_keywords": ["broken", "parts only", "box only"],
        "bundle_components": [],
        "retail_baseline_usd": retail_baseline,
        "new_deal_target_usd": new_target,
        "used_deal_target_usd": used_target,
        "deal_likelihood": (
            f"Estimated from {len(retail_prices)} retail and {len(used_prices)} secondary price points "
            f"({len(cl_samples)} active local Craigslist hits within 50 mi)."
        ),
        "trusted_retailers": trusted,
        "induction_summary": (
            f"Baseline ~${retail_baseline:.0f}; targeting <=${new_target:.0f} new / <=${used_target:.0f} used."
            if retail_baseline is not None and new_target is not None and used_target is not None
            else "No live retail baseline found yet; awaiting price research."
        ),
    }


_ACCESSORY_OUTLIER_TERMS = ("gasket", "rebuild kit", "seal kit", "bracket only", "harness only", "manual")


def _filter_msrp_outliers(
    hits: List[dict],
    canonical_name: str,
    part_number: str = "",
) -> tuple[List[float], str]:
    """Extract retail prices excluding intermediary domains, accessory sub-parts, and low outliers."""
    canon_lower = canonical_name.lower()
    part_lower = part_number.lower().strip()
    candidates: List[tuple[float, str]] = []

    for h in hits:
        url = h.get("url") or ""
        if is_non_retail_source_url(url):
            continue
        blob = f"{h.get('title', '')} {h.get('snippet', '')}"
        blob_lower = blob.lower()
        if any(term in blob_lower and term not in canon_lower for term in _ACCESSORY_OUTLIER_TERMS):
            continue
        if part_lower and len(part_lower) >= 4 and part_lower not in blob_lower and part_lower not in url.lower():
            continue
        for p in _extract_prices_from_text(blob):
            candidates.append((p, url))

    if not candidates:
        # Relax part-number constraint if nothing matched strictly
        for h in hits:
            url = h.get("url") or ""
            if is_non_retail_source_url(url):
                continue
            blob = f"{h.get('title', '')} {h.get('snippet', '')}"
            for p in _extract_prices_from_text(blob):
                candidates.append((p, url))

    if not candidates:
        return [], ""

    prices = [p for p, _ in candidates]
    if len(prices) >= 3:
        med = statistics.median(prices)
        filtered = [(p, u) for p, u in candidates if p >= med * 0.35]
        if filtered:
            candidates = filtered

    best_url = candidates[0][1]
    return [p for p, _ in candidates], best_url


def _fallback_sector(text: str) -> str:
    low = (text or "").lower()
    if any(k in low for k in ("carburetor", "holley", "msd", "aeromotive", "wilwood", "efi", "camshaft", "exhaust", "mustang", "sbf", "distributor")):
        return "automotive_performance"
    if any(k in low for k in ("brake", "alternator", "starter", "oem", "spark plug", "oil filter")):
        return "automotive_oem"
    if any(k in low for k in ("drill", "milwaukee", "dewalt", "makita", "saw", "wrench", "impact", "compressor")):
        return "tools"
    if any(k in low for k in ("ups", "battery backup", "generator", "thermostat", "faucet", "water heater")):
        return "home_improvement"
    if any(k in low for k in ("tent", "sleeping bag", "cooler", "yeti", "backpack", "camp", "kayak", "grill")):
        return "outdoor_camping"
    if any(k in low for k in ("instant pot", "espresso", "mixer", "blender", "air fryer", "cookware")):
        return "kitchen"
    if any(k in low for k in ("gpu", "laptop", "monitor", "ssd", "router", "camera", "tv")):
        return "electronics"
    return "general"


async def _stage1_validate_product(
    raw_request: str, settings: Settings
) -> tuple[dict[str, Any], List[dict]]:
    """Stage 1: Verify spelling, exact manufacturer, and canonical model/part number."""
    short_q = _clean_short_query(raw_request)
    pn_match = re.search(r"\b([A-Z0-9]{2,}-[A-Z0-9-]{2,}|\d{4,6})\b", raw_request, re.I)
    part_hint = pn_match.group(1) if pn_match else ""
    hits = await search_web(short_q, settings, max_results=5)
    if not hits and part_hint:
        hits = await search_web(part_hint, settings, max_results=5)

    sys_prompt = (
        "You validate product names and part numbers against live search results. "
        "Reply ONLY with JSON: "
        '{"canonical_name": "...", "brand": "...", "part_number": "...", '
        '"corrected_spelling": true|false, "confidence": "high|medium|low"}. '
        "Fix typos if search results clearly identify the exact product."
    )
    user_prompt = f"User Input: {raw_request}\n\nSearch Evidence:\n{hits[:5]}"
    with ai_feature_scope("induction"):
        res = await chat_json(
            sys_prompt,
            user_prompt,
            settings,
            timeout_seconds=max(45, settings.ollama_timeout_seconds),
        )
    if res and res.get("canonical_name"):
        return {
            "canonical_name": str(res["canonical_name"]).strip()[:140],
            "brand": str(res.get("brand") or "").strip(),
            "part_number": str(res.get("part_number") or part_hint).strip(),
            "corrected_spelling": bool(res.get("corrected_spelling", False)),
            "confidence": str(res.get("confidence") or "medium"),
        }, hits

    canon_fallback = raw_request.strip()[:140]
    if hits and hits[0].get("title"):
        top_title = str(hits[0]["title"]).split(" - ")[0].split("|")[0].strip()
        if top_title and len(top_title) >= 8:
            canon_fallback = top_title[:140]
    return {
        "canonical_name": canon_fallback,
        "brand": "",
        "part_number": part_hint,
        "corrected_spelling": False,
        "confidence": "medium",
    }, hits


async def _stage2_classify_sector(
    canonical_name: str, validation_hits: List[dict], settings: Settings
) -> str:
    """Stage 2: Classify the validated product into a clean industry/sector tag."""
    sys_prompt = (
        "Classify this validated product into ONE sector tag from: "
        "automotive_performance, automotive_oem, tools, home_improvement, "
        "outdoor_camping, kitchen, electronics, general. "
        'Reply ONLY with JSON: {"sector": "<tag>"}.'
    )
    snippets = [{"title": h.get("title", ""), "snippet": (h.get("snippet") or "")[:160]} for h in validation_hits[:3]]
    with ai_feature_scope("induction"):
        res = await chat_json(
            sys_prompt,
            f"Product: {canonical_name}\nContext: {snippets}",
            settings,
            timeout_seconds=max(45, settings.ollama_timeout_seconds),
        )
    if res and res.get("sector"):
        return str(res["sector"]).strip().lower()[:100]
    return _fallback_sector(canonical_name)


def _looks_like_dead_page(status: int, html_body: str = "") -> bool:
    """Return True if an HTTP response clearly indicates a 404/410 dead product page."""
    if status in (404, 410):
        return True
    if status == 200 and html_body:
        head = html_body[:4000].lower()
        if any(
            marker in head
            for marker in (
                "<title>404",
                "404 not found",
                "page not found",
                "we're sorry, we couldn't find",
                "item is no longer available",
            )
        ):
            return True
    return False


async def _probe_retail_urls_for_prices(
    hits: List[dict], part_number: str = "", limit: int = 5
) -> tuple[List[float], str, List[str], set[str]]:
    """Fetch top non-intermediary retail pages for live prices, images, and dead 404 URLs."""
    prices: List[float] = []
    img_urls: List[str] = []
    dead_urls: set[str] = set()
    src_url = ""
    part_low = part_number.lower().strip()
    probed = 0
    for h in hits:
        url = h.get("url") or ""
        if not url or is_non_retail_source_url(url):
            continue
        dom = urlparse(url).netloc.lower().removeprefix("www.")
        if any(dom.endswith(c) for c in _COVERED_DOMAINS):
            continue
        probed += 1
        if probed > limit:
            break
        try:
            html_body = ""
            cffi = await fetch_html_curl_cffi(url, timeout=6.0)
            if cffi:
                if _looks_like_dead_page(cffi[0], cffi[1]):
                    dead_urls.add(url)
                    continue
                if cffi[0] == 200:
                    html_body = cffi[1]
            else:
                async with httpx.AsyncClient(timeout=6.0, follow_redirects=True) as client:
                    resp = await client.get(url)
                    if _looks_like_dead_page(resp.status_code, resp.text):
                        dead_urls.add(url)
                        continue
                    if resp.status_code == 200:
                        html_body = resp.text
            if html_body:
                meta = extract_product_metadata(html_body)
                if meta:
                    title_low = (meta.get("title") or "").lower()
                    matches_part = not part_low or part_low in title_low or part_low in url.lower()
                    if matches_part:
                        if meta.get("price"):
                            prices.append(float(meta["price"]))
                            if not src_url:
                                src_url = url
                        img = str(meta.get("image_url") or "").strip()
                        if img.startswith("//"):
                            img = f"https:{img}"
                        if img.startswith("https://") and img not in img_urls:
                            img_urls.append(img)
        except Exception:
            continue
    return prices, src_url, img_urls, dead_urls


def _enforce_request_variant_guards(
    raw_request: str, canonical_name: str, plan: Dict[str, Any]
) -> None:
    """Ensure architecture, edition, and capacity modifiers in the request are strictly enforced."""
    combo = f"{raw_request} {canonical_name}".lower()
    req_tokens = [str(t).strip().lower() for t in (plan.get("required_tokens") or []) if str(t).strip()]
    neg_kws = [str(k).strip().lower() for k in (plan.get("negative_keywords") or []) if str(k).strip()]

    def _add_req(entry: str) -> None:
        if entry not in req_tokens:
            req_tokens.append(entry)

    def _add_neg(terms: List[str]) -> None:
        for t in terms:
            if t not in neg_kws and t not in combo:
                neg_kws.append(t)

    if "rtx spark" in combo or re.search(r"\bn1x\b", combo):
        req_tokens = [t for t in req_tokens if t != "h7407"]
        if not any("spark" in t or "n1x" in t for t in req_tokens):
            _add_req("rtx spark|n1x")
        _add_neg([
            "ryzen", "intel", "core ultra", "snapdragon", "x2 elite",
            "hx 370", "hx 375", "h7606", "hn7306", "ht5306",
            "rtx 4060", "rtx 4070", "rtx 5070", "x86", "px13", "pz14",
        ])

    cap_match = re.search(r"\b(16|24|32|64|128)\s*gb\b", raw_request, re.I)
    if cap_match and any(k in combo for k in ("proart", "laptop", "macbook", "spark", "pc", "gpu")):
        cap = cap_match.group(1)
        if not any(f"{cap}gb" in t or f"{cap} gb" in t for t in req_tokens):
            _add_req(f"{cap}gb|{cap} gb")
        other_caps = [f"{c}gb" for c in ("16", "24", "32", "64", "128") if c != cap]
        other_caps += [f"{c} gb" for c in ("16", "24", "32", "64", "128") if c != cap]
        _add_neg(other_caps)

    req_low = (raw_request or "").lower()
    wants_bare_only = any(p in req_low for p in ("bare tool", "tool only", "tool-only"))
    if not wants_bare_only:
        neg_kws = [k for k in neg_kws if k not in ("battery", "charger", "kit")]
    if "lego" in combo:
        neg_kws = [k for k in neg_kws if k not in ("pieces", "pcs")]

    plan["required_tokens"] = req_tokens
    plan["negative_keywords"] = neg_kws


async def _stage3_research_msrp_and_targets(
    canonical_name: str,
    part_number: str,
    sector: str,
    raw_request: str,
    settings: Settings,
    user_target_usd: Optional[float] = None,
) -> tuple[dict[str, Any], List[dict], List[dict], List[dict], str]:
    """Stage 3: Establish authoritative MSRP/street baseline and deal targets."""
    msrp_q = canonical_name
    if part_number and part_number.lower() not in canonical_name.lower():
        msrp_q = f"{canonical_name} {part_number}"
    retail_hits = await search_web(f"{msrp_q} MSRP OR retail price", settings, max_results=6)
    if not retail_hits and part_number:
        retail_hits = await search_web(f"{part_number} price", settings, max_results=6)
    used_hits = await search_web(f"{msrp_q} used sold price ebay", settings, max_results=6)
    cl_samples = await _probe_craigslist_sample(_clean_short_query(msrp_q), settings, radius_miles=50)

    filtered_prices, msrp_source_url = _filter_msrp_outliers(retail_hits, canonical_name, part_number)
    retail_img_urls: List[str] = []
    dead_urls: set[str] = set()
    live_url = ""
    if retail_hits:
        live_page_prices, live_url, retail_img_urls, dead_urls = await _probe_retail_urls_for_prices(
            retail_hits, part_number=part_number
        )
        if dead_urls:
            retail_hits = [h for h in retail_hits if (h.get("url") or "") not in dead_urls]
            filtered_prices, msrp_source_url = _filter_msrp_outliers(
                retail_hits, canonical_name, part_number
            )
        if len(filtered_prices) < 2 and live_page_prices:
            filtered_prices.extend(live_page_prices)
            if not msrp_source_url:
                msrp_source_url = live_url

    if not filtered_prices:
        broad_hits = await search_web(f"{canonical_name} price", settings, max_results=6)
        if broad_hits:
            retail_hits = retail_hits + [
                h for h in broad_hits if h.get("url") not in {r.get("url") for r in retail_hits}
            ]
            filtered_prices, msrp_source_url = _filter_msrp_outliers(
                retail_hits, canonical_name, part_number
            )

    sys_prompt = (
        "You are Argos, an expert deal-pricing analyst. Given a validated product, its sector, "
        "and filtered MSRP/retail & secondary-market evidence, return ONLY a JSON object with keys:\n"
        '{\n'
        '  "search_queries": ["2 to 4 concise marketplace search strings"],\n'
        '  "required_tokens": ["1 to 3 minimal lowercase tokens/synonyms like \'302|sbf\' or \'blower\' that MUST appear; always include the core product noun"],\n'
        '  "negative_keywords": ["wrong architectures (e.g. x86/ryzen/intel when ARM/Spark requested), competing models, accessories/parts (wall mount, housing, switch, vent, manual) — do NOT exclude battery/charger/kit unless user wrote bare tool or tool only"],\n'
        '  "bundle_components": [{"name": "...", "tokens": ["..."], "used_value_usd": 100, "new_value_usd": 180}],\n'
        '  "retail_baseline_usd": 450.0,\n'
        '  "msrp_source_url": "https://...",\n'
        '  "new_deal_target_usd": 380.0,\n'
        '  "used_deal_target_usd": 250.0,\n'
        '  "deal_likelihood": "1-2 sentences on supply & odds of hitting target new vs secondary",\n'
        '  "induction_summary": "concise 2-sentence buyer brief"\n'
        '}\n'
        "Ignore outlier prices from gaskets, hardware kits, or accessories. "
        "Populate bundle_components ONLY if the user mentioned optional kit/bundle add-ons."
    )
    user_target_note = (
        f"User Explicit Max Target Override: ${user_target_usd:.2f} "
        "(HONOR THIS USER TARGET for new_deal_target_usd, and calibrate used_deal_target_usd <= this cap.)\n"
        if user_target_usd and user_target_usd > 0
        else ""
    )
    user_prompt = (
        f"Validated Product: {canonical_name} (Part#: {part_number or 'N/A'})\n"
        f"Sector: {sector} | Original Request: {raw_request}\n"
        f"{user_target_note}"
        f"Filtered Retail Prices Observed: {filtered_prices}\n\n"
        f"MSRP / Retail Snippets:\n{retail_hits[:6]}\n\n"
        f"Used/Sold Snippets:\n{used_hits[:5]}\n\n"
        f"Local Craigslist Sample (50 mi around {settings.home_postal}):\n{cl_samples[:6]}"
    )
    with ai_feature_scope("induction"):
        plan = await chat_json(sys_prompt, user_prompt, settings)
    llm_succeeded = bool(plan)
    if not plan:
        plan = _fallback_research_plan(canonical_name, retail_hits, used_hits, cl_samples)
        if filtered_prices:
            baseline = round(statistics.median(filtered_prices), 2)
            plan["retail_baseline_usd"] = baseline
            plan["new_deal_target_usd"] = round(baseline * 0.85, 2)
            if not used_hits and not cl_samples:
                plan["used_deal_target_usd"] = round(baseline * 0.60, 2)
    plan.setdefault("name", canonical_name)
    _enforce_request_variant_guards(raw_request, canonical_name, plan)
    plan.setdefault("category", sector)
    plan["_has_real_evidence"] = bool(llm_succeeded or filtered_prices)
    plan["_filtered_prices"] = filtered_prices
    plan["_retail_image_urls"] = retail_img_urls
    resolved_msrp_url = str(plan.get("msrp_source_url") or msrp_source_url or "").strip()
    if resolved_msrp_url in dead_urls or is_non_retail_source_url(resolved_msrp_url):
        resolved_msrp_url = live_url or (msrp_source_url if not is_non_retail_source_url(msrp_source_url) else "")
    return plan, retail_hits, used_hits, cl_samples, resolved_msrp_url


async def _stage4_discover_sector_retailers(
    canonical_name: str,
    part_number: str,
    sector: str,
    retail_hits: List[dict],
    settings: Settings,
) -> tuple[List[Dict[str, Any]], List[dict]]:
    """Stage 4: Research community-recommended retailers and verify they carry the product."""
    forum_hits = await search_web(
        f"{canonical_name} best place to buy reddit OR forum", settings, max_results=5
    )
    dealer_hits = await search_web(
        f"{canonical_name} authorized dealer OR retailer OR in stock", settings, max_results=5
    )
    community_hits = forum_hits + [
        h for h in dealer_hits if h.get("url") not in {f.get("url") for f in forum_hits}
    ]
    sys_prompt = (
        "Given community/forum discussions, dealer/stockist results, and retail hits for a validated product and sector, "
        "return ONLY JSON: "
        '{"trusted_retailers": [{"name": "...", "domain": "example.com", "notes": "...", "uncommon": true|false}]}. '
        "Only include retailers that actually stock this product/sector in positive contexts. "
        "Never include price trackers, coupon sites, Craigslist, eBay, or Facebook."
    )
    with ai_feature_scope("induction"):
        res = await chat_json(
            sys_prompt,
            f"Product: {canonical_name} | Sector: {sector}\nCommunity & Dealer Hits:\n{community_hits[:8]}\nRetail Hits:\n{retail_hits[:5]}",
            settings,
            timeout_seconds=max(45, settings.ollama_timeout_seconds),
        )
    candidates = (res or {}).get("trusted_retailers") or []
    if not isinstance(candidates, list):
        candidates = []

    retail_domains = {
        urlparse(h.get("url", "")).netloc.lower().removeprefix("www.")
        for h in retail_hits
        if h.get("url")
    }
    probe_term = part_number or _clean_short_query(canonical_name)
    verified: List[Dict[str, Any]] = []
    seen: set[str] = set()

    for tr in candidates:
        if not isinstance(tr, dict):
            continue
        dom = str(tr.get("domain") or "").strip().lower().removeprefix("www.")
        if not dom or dom in seen or is_non_retail_source_url(dom):
            continue
        if any(dom.endswith(c) for c in _COVERED_DOMAINS):
            continue
        seen.add(dom)
        # Verify the retailer actually carries this product/brand
        if dom not in retail_domains and len(verified) < 6:
            probe = await search_web(f"site:{dom} {probe_term}", settings, max_results=2)
            if not probe:
                continue
        entry = {**tr, "domain": dom}
        if not entry.get("url") and dom in {
            urlparse(h.get("url", "")).netloc.lower().removeprefix("www.")
            for h in retail_hits
            if h.get("url")
        }:
            for h in retail_hits:
                u = str(h.get("url") or "")
                if (
                    urlparse(u).netloc.lower().removeprefix("www.") == dom
                    and not is_non_retail_source_url(u)
                ):
                    entry["url"] = u
                    break
        verified.append(entry)
        if len(verified) >= 8:
            break

    return verified, forum_hits


def _slug_title_from_url(url: str) -> str:
    path = urlparse(url).path.strip("/")
    if not path:
        return urlparse(url).netloc or url
    slug = path.split("/")[-1]
    return re.sub(r"[-_]+", " ", slug).strip().title() or url


def _build_structured_spec_from_plan(
    *,
    item_name: str,
    raw_request: str,
    category: str,
    part_number: str = "",
    negative_keywords: Optional[List[str]] = None,
    msrp_source_url: str = "",
    plan: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Derive a typed structured_spec dict from induction results."""
    raw_spec = (plan or {}).get("structured_spec") if isinstance(plan, dict) else None
    spec_in: Dict[str, Any] = dict(raw_spec) if isinstance(raw_spec, dict) else {}
    text_lc = f"{item_name} {raw_request}".lower()
    if not spec_in.get("brand"):
        first_word = (item_name or raw_request or "").strip().split(" ", 1)[0].strip(",.")
        if first_word and len(first_word) >= 3 and first_word.isalpha():
            spec_in["brand"] = first_word
    if part_number and not spec_in.get("model_numbers"):
        spec_in["model_numbers"] = [part_number]
    if "genuine" in text_lc or "oem" in text_lc or "holley" in text_lc or "ac hydraulics" in text_lc:
        spec_in.setdefault("must_be_genuine", True)
    kit_m = re.search(r"\b(\d+\s*x\s*\d+\s*gb)\b", text_lc)
    if kit_m and not spec_in.get("kit_geometry"):
        spec_in["kit_geometry"] = kit_m.group(1).replace(" ", "")
    elif "bare tool" in text_lc and not spec_in.get("kit_geometry"):
        spec_in["kit_geometry"] = "bare_tool"
    if msrp_source_url and not spec_in.get("baseline_source"):
        dom = urlparse(msrp_source_url).netloc.lower().removeprefix("www.")
        spec_in["baseline_source"] = dom or msrp_source_url[:120]
    return normalize_structured_spec(
        spec_in,
        name=item_name,
        category=category,
        negative_keywords=negative_keywords,
    )


async def induct_item(
    raw_request: str,
    settings: Settings,
    is_hot: bool = False,
    auto_activate: bool = False,
    override_payload: Optional[Dict[str, Any]] = None,
    fetch_image: bool = True,
    user_id: Optional[int] = None,
    watch_mode: str = "deal",
    watch_url: str = "",
    max_price_usd: Optional[float] = None,
    custom_name: str = "",
    is_wishlisted: bool = False,
    wishlist_visibility: str = "private",
    wishlist_notes: str = "",
    pinned_url: str = "",
    variant_specs: Optional[Dict[str, Any]] = None,
    existing_item_id: Optional[int] = None,
) -> int:
    """Research an item via 4 staged steps outside any DB transaction, then persist."""
    owner_user = None
    with get_session() as session:
        if user_id is not None:
            owner_user = session.get(User, user_id)
        if owner_user is None:
            owner_user = session.scalars(select(User).order_by(User.id.asc())).first()
        resolved_user_id = owner_user.id if owner_user else user_id
    eff_settings = settings_for_user(settings, owner_user)
    short_q = _clean_short_query(raw_request)
    retail_hits: List[dict] = []
    used_hits: List[dict] = []
    forum_hits: List[dict] = []
    cl_samples: List[dict] = []
    msrp_source_url = ""

    mode = "in_stock" if str(watch_mode or "deal").strip().lower() == "in_stock" else "deal"
    clean_watch_url = (watch_url or "").strip()
    raw_is_url = raw_request.strip().startswith(("http://", "https://"))
    if not clean_watch_url and raw_is_url:
        clean_watch_url = raw_request.strip()
    initial_stock_state = "unknown"
    url_only_stock_mode = mode == "in_stock" and bool(clean_watch_url) and raw_is_url
    user_target = _to_float(max_price_usd)

    if override_payload is None and url_only_stock_mode:
        parsed, fetch_err = await fetch_stock_page(clean_watch_url, eff_settings)
        dom = urlparse(clean_watch_url).netloc.lower().removeprefix("www.")
        resolved_name = (
            (custom_name or "").strip()
            or (parsed.title if parsed and parsed.title else "")
            or _slug_title_from_url(clean_watch_url)
        )[:255]
        if parsed and parsed.in_stock is True:
            initial_stock_state = "in_stock"
        elif parsed and parsed.in_stock is False:
            initial_stock_state = "out_of_stock"
        status_note = (
            f"{initial_stock_state} ({parsed.reason})"
            if parsed is not None
            else f"unknown ({fetch_err or 'fetch failed'})"
        )
        plan = {
            "name": resolved_name,
            "category": "in_stock_watch",
            "search_queries": [resolved_name[:80]],
            "required_tokens": [],
            "negative_keywords": [],
            "bundle_components": [],
            "retail_baseline_usd": parsed.price_usd if parsed and parsed.price_usd else None,
            "new_deal_target_usd": user_target if user_target and user_target > 0 else None,
            "used_deal_target_usd": user_target if user_target and user_target > 0 else None,
            "deal_likelihood": f"Direct URL in-stock monitor ({dom or 'retailer'}) — alerts on restock{' up to $' + f'{user_target:,.2f}' if user_target else ' regardless of price'}; initial state: {initial_stock_state}",
            "trusted_retailers": [{"name": dom, "domain": dom, "url": clean_watch_url}] if dom else [],
            "active_providers": ["stock_page"],
            "induction_summary": f"Monitoring {clean_watch_url} for availability transitions (out-of-stock to orderable). Observed: {status_note}.",
            "image_url": parsed.image_url if parsed and parsed.image_url else None,
            "_retail_image_urls": [parsed.image_url] if parsed and parsed.image_url else [],
        }
        msrp_source_url = clean_watch_url
    elif override_payload is None:
        seed_parsed = None
        if clean_watch_url:
            seed_parsed, _ = await fetch_stock_page(clean_watch_url, eff_settings)
            if seed_parsed and seed_parsed.in_stock is True:
                initial_stock_state = "in_stock"
            elif seed_parsed and seed_parsed.in_stock is False:
                initial_stock_state = "out_of_stock"
        research_input = (
            (custom_name or "").strip()
            or (seed_parsed.title if seed_parsed and seed_parsed.title else "")
            or (_slug_title_from_url(clean_watch_url) if raw_is_url and clean_watch_url else raw_request)
        )
        val_info, val_hits = await _stage1_validate_product(research_input, eff_settings)
        canonical_name = (custom_name or "").strip() or val_info["canonical_name"]
        part_number = val_info["part_number"]
        sector = await _stage2_classify_sector(canonical_name, val_hits, eff_settings)
        plan, retail_hits, used_hits, cl_samples, msrp_source_url = await _stage3_research_msrp_and_targets(
            canonical_name,
            part_number,
            sector,
            research_input,
            eff_settings,
            user_target_usd=user_target,
        )
        trusted_candidates, forum_hits = await _stage4_discover_sector_retailers(
            canonical_name, part_number, sector, retail_hits, eff_settings
        )
        plan["name"] = canonical_name
        plan["category"] = sector
        if clean_watch_url:
            w_dom = urlparse(clean_watch_url).netloc.lower().removeprefix("www.")
            if w_dom and not any((t.get("domain") or "").lower().removeprefix("www.") == w_dom for t in trusted_candidates):
                trusted_candidates.insert(0, {"name": w_dom, "domain": w_dom, "url": clean_watch_url})
        plan["trusted_retailers"] = trusted_candidates
        if mode == "in_stock":
            # In Availability mode, alert on any in-stock match unless user supplied a max price cap.
            cap = user_target if (user_target is not None and user_target > 0) else None
            plan["new_deal_target_usd"] = cap
            plan["used_deal_target_usd"] = cap
            cap_note = f"up to ${cap:,.2f}" if cap is not None else "at any price"
            plan["induction_summary"] = (
                f"Availability Hunt across retailers & marketplaces ({cap_note}). "
                f"{str(plan.get('induction_summary') or '').strip()}"
            ).strip()
        elif user_target is not None and user_target > 0:
            plan["new_deal_target_usd"] = user_target
            cur_used = _to_float(plan.get("used_deal_target_usd"))
            if cur_used is None or cur_used > user_target:
                plan["used_deal_target_usd"] = round(user_target * 0.85, 2)
            base_sum = str(plan.get("induction_summary") or "").strip()
            override_note = f"Honoring your ${user_target:,.2f} target price preference."
            if override_note not in base_sum:
                plan["induction_summary"] = f"{override_note} {base_sum}".strip()
        if seed_parsed and seed_parsed.image_url:
            plan.setdefault("_retail_image_urls", [])
            plan["_retail_image_urls"].insert(0, seed_parsed.image_url)
        if msrp_source_url and msrp_source_url not in str(plan.get("induction_summary") or ""):
            plan["induction_summary"] = (
                f"{plan.get('induction_summary', '').strip()} (MSRP ref: {msrp_source_url})"
            ).strip()
    else:
        plan = dict(override_payload)

    retail_baseline = _to_float(plan.get("retail_baseline_usd"))
    new_target = _to_float(plan.get("new_deal_target_usd"))
    used_target = _to_float(plan.get("used_deal_target_usd"))
    radius = int(plan.get("radius_miles") or recommended_radius_miles(retail_baseline, settings))

    category = str(plan.get("category") or "general")[:100]
    item_name = str(plan.get("name") or raw_request)[:255]
    trusted_retailers = plan.get("trusted_retailers") or []
    if not isinstance(trusted_retailers, list):
        trusted_retailers = []
    trusted_retailers = _merge_default_retailers(trusted_retailers, category, f"{item_name} {raw_request}")
    resolved_providers = plan.get("active_providers") or select_providers_for_item(
        category=category,
        item_text=f"{item_name} {raw_request}",
        has_watch_url=bool(clean_watch_url),
    )
    item_queries = [str(q) for q in (plan.get("search_queries") or [short_q])][:5]
    structured_spec = _build_structured_spec_from_plan(
        item_name=item_name,
        raw_request=raw_request,
        category=category,
        part_number=locals().get("part_number", ""),
        negative_keywords=[str(k) for k in (plan.get("negative_keywords") or [])],
        msrp_source_url=locals().get("msrp_source_url", ""),
        plan=plan,
    )
    image_meta: Dict[str, Any] = {"image_url": "", "image_data": None, "image_mime": ""}
    if fetch_image:
        image_meta = await fetch_product_image(
            item_name=item_name,
            search_queries=item_queries,
            retail_urls=plan.get("_retail_image_urls") or [],
            preferred_url=plan.get("image_url"),
            searxng_url=eff_settings.searxng_url,
        )

    with get_session() as session:
        if existing_item_id is not None:
            item = session.get(WatchItem, existing_item_id)
            if not item:
                raise ValueError(f"Queued WatchItem {existing_item_id} not found")
            item.name = item_name
            item.category = category
            item.search_queries = item_queries
            item.required_tokens = plan.get("required_tokens") or []
            item.negative_keywords = [str(k) for k in (plan.get("negative_keywords") or [])]
            item.bundle_components = plan.get("bundle_components") or []
            if retail_baseline is not None:
                item.retail_baseline_usd = retail_baseline
            item.new_deal_target_usd = new_target
            item.used_deal_target_usd = used_target
            item.deal_likelihood = str(plan.get("deal_likelihood") or "")
            item.trusted_retailers = trusted_retailers
            item.active_providers = resolved_providers
            item.radius_miles = radius
            item.watch_mode = mode
            item.watch_url = clean_watch_url
            item.last_stock_state = initial_stock_state
            item.structured_spec = structured_spec
            item.induction_summary = str(plan.get("induction_summary") or "")
            item.research_status = (
                "failed"
                if (mode == "deal" and retail_baseline is None and not plan.get("_has_real_evidence", True))
                else "ready"
            )
            item.research_error = (
                "Could not determine retail baseline (no live retail prices found); click Re-research to retry."
                if item.research_status == "failed"
                else ""
            )
            if image_meta.get("image_url") or image_meta.get("image_data"):
                item.image_url = str(image_meta.get("image_url") or "")
                item.image_data = image_meta.get("image_data")
                item.image_mime = str(image_meta.get("image_mime") or "")
        else:
            item = WatchItem(
                user_id=resolved_user_id,
                name=item_name,
                raw_request=raw_request,
                category=category,
                search_queries=item_queries,
                required_tokens=plan.get("required_tokens") or [],
                negative_keywords=[str(k) for k in (plan.get("negative_keywords") or [])],
                bundle_components=plan.get("bundle_components") or [],
                retail_baseline_usd=retail_baseline,
                new_deal_target_usd=new_target,
                used_deal_target_usd=used_target,
                deal_likelihood=str(plan.get("deal_likelihood") or ""),
                trusted_retailers=trusted_retailers,
                active_providers=resolved_providers,
                radius_miles=radius,
                is_hot=is_hot,
                watch_mode=mode,
                watch_url=clean_watch_url,
                last_stock_state=initial_stock_state,
                status="active" if auto_activate else "pending_approval",
                research_status="ready",
                research_error="",
                is_wishlisted=bool(is_wishlisted),
                wishlist_visibility=wishlist_visibility or "private",
                wishlist_notes=(wishlist_notes or "").strip(),
                pinned_url=(pinned_url or "").strip(),
                variant_specs=dict(variant_specs or {}),
                structured_spec=structured_spec,
                induction_summary=str(plan.get("induction_summary") or ""),
                image_url=str(image_meta.get("image_url") or ""),
                image_data=image_meta.get("image_data"),
                image_mime=str(image_meta.get("image_mime") or ""),
            )
            session.add(item)
        session.flush()
        save_spec_cache(session, item)

        # Store observed benchmarks from research + local Craigslist probe (excluding forums/discussion/classifieds URLs and outlier prices).
        for hit in retail_hits[:5]:
            hit_url = str(hit.get("url") or "")
            if is_non_retail_source_url(hit_url):
                continue
            for p in _extract_prices_from_text(
                f"{hit.get('title', '')} {hit.get('snippet', '')}"
            )[:1]:
                hit_text_lc = f"{hit.get('title', '')} {hit_url}".lower()
                if any(k in f"{item_name} {raw_request}".lower() for k in ("steam", "pc - dlc", "pc key")) and any(
                    c in hit_text_lc for c in ("ps5", "ps4", "playstation", "xbox", "nintendo switch")
                ) and "pc" not in hit_text_lc and "steam" not in hit_text_lc:
                    continue
                if retail_baseline and retail_baseline > 0 and (p < retail_baseline * 0.25 or p > retail_baseline * 3.0):
                    continue
                session.add(
                    PriceBenchmark(
                        watch_item_id=item.id,
                        source=urlparse(hit_url).netloc or "web",
                        market_type="new",
                        price_usd=p,
                        url=hit_url,
                        title=hit.get("title", "")[:250],
                    )
                )
        for cl in cl_samples[:5]:
            if cl.get("price_usd"):
                session.add(
                    PriceBenchmark(
                        watch_item_id=item.id,
                        source="craigslist",
                        market_type="used",
                        price_usd=float(cl["price_usd"]),
                        url=cl.get("url", ""),
                        title=str(cl.get("title", ""))[:250],
                    )
                )

        if retail_baseline and msrp_source_url and not is_non_retail_source_url(msrp_source_url):
            session.add(
                PriceBenchmark(
                    watch_item_id=item.id,
                    source="msrp_induction",
                    market_type="new",
                    price_usd=retail_baseline,
                    shipping_usd=0.0,
                    url=msrp_source_url,
                    title=item_name,
                )
            )

        # Record any uncommon forum/Reddit-recommended retailers without dedicated scrapers.
        for tr in trusted_retailers:
            if not isinstance(tr, dict):
                continue
            dom = str(tr.get("domain") or "").lower().removeprefix("www.")
            if tr.get("uncommon") and dom and not any(dom.endswith(c) for c in _COVERED_DOMAINS):
                upsert_provider_gap(
                    session=session,
                    domain=dom,
                    retailer_name=str(tr.get("name") or dom),
                    recommended_by="induction_forum_research",
                    reason=str(tr.get("notes") or "Uncommon niche retailer without dedicated plugin"),
                    sample_item=item.name,
                )

        return item.id


def _to_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    try:
        return round(float(val), 2)
    except (TypeError, ValueError):
        return None

async def reinduct_item(
    item_id: int,
    settings: Settings,
    fetch_image: bool = False,
) -> Optional[dict]:
    """Re-run the 4-stage research pipeline on an existing WatchItem without losing listing history."""
    eff_settings = settings
    with get_session() as session:
        item = session.get(WatchItem, item_id)
        if not item:
            return None
        eff_settings = settings_for_user(settings, item.owner)
        old_name = item.name
        raw_req = item.raw_request or item.name
        search_seed = old_name if (old_name and len(old_name) >= len(raw_req)) else raw_req
        live_retail_prices = [
            float(lst.landed_cost_usd)
            for lst in item.listings
            if lst.landed_cost_usd
            and lst.landed_cost_usd > 5.0
            and lst.condition == "new"
            and lst.state not in ("quiesced_false_positive", "quiesced_wrong_item", "ignored")
        ]

    val_info, val_hits = await _stage1_validate_product(search_seed, eff_settings)
    canonical_name = val_info["canonical_name"] or old_name
    part_number = val_info["part_number"]
    sector = await _stage2_classify_sector(canonical_name, val_hits, eff_settings)
    plan, retail_hits, _, _, msrp_source_url = await _stage3_research_msrp_and_targets(
        canonical_name, part_number, sector, search_seed, eff_settings
    )
    trusted_candidates, _ = await _stage4_discover_sector_retailers(
        canonical_name, part_number, sector, retail_hits, eff_settings
    )
    trusted_retailers = _merge_default_retailers(trusted_candidates, sector, f"{canonical_name} {raw_req}")

    has_real_evidence = bool(plan.get("_has_real_evidence"))
    filtered_prices = plan.get("_filtered_prices") or []
    retail_baseline = _to_float(plan.get("retail_baseline_usd"))
    new_target = _to_float(plan.get("new_deal_target_usd"))
    used_target = _to_float(plan.get("used_deal_target_usd"))

    min_live_retail = min(live_retail_prices) if live_retail_prices else None
    if min_live_retail and retail_baseline is not None and not filtered_prices:
        if retail_baseline < min_live_retail * 0.85:
            retail_baseline = round(min_live_retail, 2)
            new_target = round(retail_baseline * 0.88, 2)

    item_queries = [str(q) for q in (plan.get("search_queries") or [_clean_short_query(canonical_name)])][:5]
    summary = str(plan.get("induction_summary") or "")
    if msrp_source_url and msrp_source_url not in summary:
        summary = f"{summary.strip()} (MSRP ref: {msrp_source_url})".strip()

    with get_session() as session:
        item = session.get(WatchItem, item_id)
        if not item:
            return None
        if not has_real_evidence and item.retail_baseline_usd:
            # Never overwrite an existing baseline with blank/fallback $300 garbage
            if min_live_retail and min_live_retail > item.retail_baseline_usd:
                item.retail_baseline_usd = round(min_live_retail, 2)
                item.updated_at = utcnow()
            session.flush()
            return {
                "id": item.id,
                "name": item.name,
                "category": item.category,
                "retail_baseline_usd": item.retail_baseline_usd,
                "new_deal_target_usd": item.new_deal_target_usd,
                "used_deal_target_usd": item.used_deal_target_usd,
                "trusted_retailers_count": len(item.trusted_retailers or []),
                "skipped": True,
                "reason": "insufficient_live_evidence",
            }

        item.name = canonical_name[:255]
        item.category = sector[:100]
        item.structured_spec = _build_structured_spec_from_plan(
            item_name=item.name,
            raw_request=item.raw_request,
            category=item.category,
            part_number=part_number,
            negative_keywords=[str(k) for k in (plan.get("negative_keywords") or item.negative_keywords or [])],
            msrp_source_url=msrp_source_url or "",
            plan=plan,
        )
        if item_queries:
            item.search_queries = item_queries
        if plan.get("required_tokens"):
            item.required_tokens = plan["required_tokens"]
        _enforce_request_variant_guards(item.raw_request, item.name, plan)
        if plan.get("required_tokens"):
            item.required_tokens = plan["required_tokens"]
        if plan.get("negative_keywords"):
            item.negative_keywords = [str(k) for k in plan["negative_keywords"]]
        if retail_baseline is not None:
            item.retail_baseline_usd = retail_baseline
        if new_target is not None:
            item.new_deal_target_usd = new_target
        if used_target is not None:
            item.used_deal_target_usd = used_target
        if trusted_retailers:
            item.trusted_retailers = trusted_retailers
        if plan.get("deal_likelihood"):
            item.deal_likelihood = str(plan["deal_likelihood"])
        if summary:
            item.induction_summary = summary
        item.updated_at = utcnow()
        if retail_baseline and msrp_source_url and not is_non_retail_source_url(msrp_source_url):
            session.add(
                PriceBenchmark(
                    watch_item_id=item.id,
                    source="msrp_induction",
                    market_type="new",
                    price_usd=retail_baseline,
                    shipping_usd=0.0,
                    url=msrp_source_url,
                    title=item.name,
                )
            )
        session.flush()
        save_spec_cache(session, item)
        return {
            "id": item.id,
            "name": item.name,
            "category": item.category,
            "retail_baseline_usd": item.retail_baseline_usd,
            "new_deal_target_usd": item.new_deal_target_usd,
            "used_deal_target_usd": item.used_deal_target_usd,
            "trusted_retailers_count": len(item.trusted_retailers or []),
        }


def enqueue_item_research(
    raw_request: str,
    settings: Settings,
    *,
    is_hot: bool = False,
    auto_activate: bool = True,
    user_id: Optional[int] = None,
    watch_mode: str = "deal",
    watch_url: str = "",
    max_price_usd: Optional[float] = None,
    custom_name: str = "",
    image_url: str = "",
    is_wishlisted: bool = False,
    wishlist_visibility: str = "private",
    wishlist_notes: str = "",
    pinned_url: str = "",
    variant_specs: Optional[Dict[str, Any]] = None,
) -> int:
    """Create a provisional WatchItem immediately and queue background research."""
    mode = "in_stock" if str(watch_mode or "deal").strip().lower() == "in_stock" else "deal"
    clean_url = (watch_url or "").strip()
    raw_is_url = raw_request.strip().startswith(("http://", "https://"))
    if not clean_url and raw_is_url:
        clean_url = raw_request.strip()
    url_only_stock = mode == "in_stock" and bool(clean_url) and raw_is_url
    provisional_name = (
        (custom_name or "").strip()
        or (raw_request.strip() if not raw_is_url else "")
        or (_slug_title_from_url(clean_url) if clean_url else "New Watch Item")
    )[:255]
    with get_session() as session:
        owner = session.get(User, user_id) if user_id is not None else None
        if owner is None:
            owner = session.scalars(select(User).order_by(User.id.asc())).first()
        resolved_uid = owner.id if owner else user_id
        default_vis = owner.default_wishlist_visibility if owner else "private"
        vis = (wishlist_visibility or default_vis or "private").strip().lower()
        target_usd = _to_float(max_price_usd)
        cached = lookup_spec_cache(session, raw_request)
        initial_spec = (
            dict(cached.structured_spec)
            if cached and isinstance(cached.structured_spec, dict)
            else normalize_structured_spec({}, name=provisional_name, category="general")
        )
        item = WatchItem(
            user_id=resolved_uid,
            name=provisional_name,
            raw_request=raw_request,
            category=cached.category if cached and not url_only_stock else ("in_stock_watch" if url_only_stock else "researching"),
            search_queries=[_clean_short_query(provisional_name)],
            new_deal_target_usd=target_usd,
            active_providers=["stock_page"] if url_only_stock else default_active_providers(),
            radius_miles=recommended_radius_miles(target_usd, settings),
            is_hot=is_hot,
            watch_mode=mode,
            watch_url=clean_url,
            last_stock_state="unknown",
            status="active" if auto_activate else "pending_approval",
            research_status="queued",
            research_error="",
            is_wishlisted=bool(is_wishlisted),
            wishlist_visibility=vis,
            wishlist_notes=(wishlist_notes or "").strip(),
            pinned_url=(pinned_url or "").strip(),
            variant_specs=dict(variant_specs or {}),
            structured_spec=initial_spec,
            induction_summary=(
                f"Monitoring {clean_url} for back-in-stock availability..."
                if url_only_stock
                else "Queued for background availability & market research..."
            ),
            image_url=(image_url or "").strip()[:1000],
        )
        session.add(item)
        session.flush()
        if settings.enable_queue_dispatch:
            from argos.job_queue import enqueue_job

            enqueue_job(
                session,
                queue="ai",
                job_type="induct_item",
                watch_item_id=item.id,
                priority=2,
            )
        return item.id


async def process_queued_item_research(
    item_id: int,
    settings: Settings,
    fetch_image: bool = True,
) -> Optional[int]:
    """Claim one queued WatchItem and run full induction research in place."""
    with get_session() as session:
        item = session.get(WatchItem, item_id)
        if not item or item.research_status not in ("queued", "failed"):
            return None
        item.research_status = "researching"
        item.research_error = ""
        raw_req = item.raw_request
        uid = item.user_id
        is_hot = item.is_hot
        auto_act = item.status == "active"
        mode = item.watch_mode
        w_url = item.watch_url
        max_price = item.new_deal_target_usd
        cname = item.name if not item.raw_request.strip().startswith(("http://", "https://")) else ""
        session.flush()

    try:
        return await induct_item(
            raw_request=raw_req,
            settings=settings,
            is_hot=is_hot,
            auto_activate=auto_act,
            fetch_image=fetch_image,
            user_id=uid,
            watch_mode=mode,
            watch_url=w_url,
            max_price_usd=max_price,
            custom_name=cname,
            existing_item_id=item_id,
        )
    except Exception as exc:
        logger.exception("Queued research failed for item %s: %s", item_id, exc)
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            if item:
                item.research_status = "failed"
                item.research_error = str(exc)[:500]
        return None

"""Universal retail search + JSON-LD/OpenGraph + Exa/snippet price extraction."""

import asyncio
import hashlib
import html as html_lib
import importlib.util
import json
import logging
import re
import shutil
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx
from bs4 import BeautifulSoup

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import BaseProvider, ProviderCapabilities, ProviderResult, RawListing
from argos.providers.browser_utils import (
    BROWSER_LOCK,
    fetch_html_curl_cffi,
    get_async_playwright,
    is_browser_available,
    stealth_browser_session,
)
from argos.providers.link_resolver import (
    clean_retailer_url,
    is_intermediary_domain,
    is_non_retail_source_url,
    resolve_and_validate_url,
)
from argos.providers.registry import register_provider
from argos.providers.stock_page import parse_stock_page
from argos.providers.web_search import (
    fetch_urls_exa,
    search_google_shopping_serpapi,
    search_web,
)

logger = logging.getLogger(__name__)

_SKIP_DOMAINS = {
    "craigslist.org",
    "ebay.com",
    "facebook.com",
    "reddit.com",
    "youtube.com",
    "pinterest.com",
    "tiktok.com",
    "instagram.com",
}

_SKIP_URL_SEGMENTS = ("/tips/", "/buying-guides/", "/how-to/", "/blog/", "/review/", "/reviews/", "/award", "/news/", "/press/", "/laptops/for-")

_PRODUCT_SITE_HINTS = {
    "summitracing.com": "summitracing.com/parts",
    "homedepot.com": "homedepot.com/p",
    "autozone.com": "autozone.com/p",
    "jegs.com": "jegs.com/i",
    "borlainduction.com": "borlainduction.com/product",
    "holley.com": "holley.com/products",
    "microcenter.com": "microcenter.com/product",
}

_PRODUCT_PATH_HINTS = ("/p/", "/i/", "/parts/", "/product/", "/shop/", "/dp/", "/inline-skates/")
_CATEGORY_PATH_HINTS = ("/c/", "/t/", "/category/", "/product-category/", "/kit-category/", "/search")


def _trusted_entry_for_domain(
    dom: str, trusted_map: Dict[str, dict]
) -> Optional[Tuple[str, dict]]:
    """Return matching (trusted_domain, entry) for exact domain or parent domain."""
    if not dom:
        return None
    if dom in trusted_map:
        return dom, trusted_map[dom]
    for tdom, entry in trusted_map.items():
        if dom.endswith("." + tdom):
            return tdom, entry
    return None


def _url_priority_key(url: str) -> int:
    """Rank likely product detail pages ahead of category/search pages."""
    path = urlparse(url).path.lower()
    if any(seg in path for seg in _PRODUCT_PATH_HINTS):
        return 0
    if any(seg in path for seg in _CATEGORY_PATH_HINTS):
        return 2
    return 1

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def _domain_of(url: str) -> str:
    host = urlparse(url).netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _safe_float(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        return float(val)
    cleaned = re.sub(r"[^\d.]", "", str(val))
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _is_out_of_stock_text(text: str) -> bool:
    head = (text or "")[:1200].lower()
    return any(
        tok in head
        for tok in (
            "out of stock",
            "sold out",
            "currently unavailable",
            "no longer available",
            "discontinued",
            "404 not found",
            "page not found",
        )
    )


def extract_price_from_text(
    text: str, baseline_usd: Optional[float] = None
) -> Optional[float]:
    """Extract current retail price from indexed snippet/Exa text, ignoring savings/shipping."""
    if not text or _is_out_of_stock_text(text):
        return None
    # Focus on hero section at top of page before related-parts carousels.
    head = text[:1000]
    # Remove savings & shipping-threshold phrases so they aren't parsed as item price.
    cleaned = re.sub(
        r"(?:you\s+)?save(?:\s+up\s+to)?\s*\$?\s*[\d,]+(?:\.\d{1,2})?",
        " ",
        head,
        flags=re.I,
    )
    cleaned = re.sub(
        r"(?:free\s+shipping\s+over|orders\s+over|shipping\s+over)\s*\$\s*[\d,]+(?:\.\d{1,2})?",
        " ",
        cleaned,
        flags=re.I,
    )

    # Match both standard ($2,338.95) and split-cent ($ 456 95) price tokens.
    pattern = re.compile(
        r"\$\s*([\d,]+(?:\.\d{1,2}|\s+\d{2}(?=\s|$|\$)))"
    )
    candidates: List[float] = []
    for m in pattern.finditer(cleaned):
        raw_num = re.sub(r"\s+", ".", m.group(1).strip().replace(",", ""))
        try:
            val = float(raw_num)
        except ValueError:
            continue
        if val <= 5.0 or val > 50000.0:
            continue
        if baseline_usd and baseline_usd >= 50.0 and val < baseline_usd * 0.30:
            continue
        candidates.append(round(val, 2))
        if len(candidates) >= 2:
            break

    if not candidates:
        return None
    # When a page shows crossed-out MSRP followed by sale price, pick the lower valid price.
    return min(candidates)


def _walk_jsonld_products(obj: Any) -> List[dict]:
    found: List[dict] = []
    if isinstance(obj, list):
        for elem in obj:
            found.extend(_walk_jsonld_products(elem))
    elif isinstance(obj, dict):
        t = obj.get("@type")
        types = [t] if isinstance(t, str) else (t if isinstance(t, list) else [])
        if any("Product" in str(x) for x in types):
            found.append(obj)
        if "@graph" in obj:
            found.extend(_walk_jsonld_products(obj["@graph"]))
        if "hasVariant" in obj:
            found.extend(_walk_jsonld_products(obj["hasVariant"]))
    return found


def _extract_dom_title(soup: BeautifulSoup) -> str:
    tag = soup.find("meta", attrs={"property": "og:title"}) or soup.find("title")
    raw = (
        tag.get("content")
        if tag and tag.has_attr("content")
        else (tag.get_text(" ", strip=True) if tag else "")
    )
    return html_lib.unescape(str(raw or "")).strip()


def _enrich_product_title(ld_name: str, dom_title: str) -> str:
    """Include fuller page title when JSON-LD name is just a short SKU/model code."""
    clean_ld = html_lib.unescape(str(ld_name or "")).strip()
    if not clean_ld:
        return dom_title
    if dom_title and len(clean_ld.split()) <= 2 and len(dom_title) > len(clean_ld) + 6:
        if clean_ld.lower() in dom_title.lower():
            return dom_title[:250]
        return f"{dom_title} ({clean_ld})"[:250]
    return clean_ld[:250]


def _extract_offer_price(off: dict) -> Optional[float]:
    price = _safe_float(off.get("price") or off.get("lowPrice"))
    if price and price > 1.0:
        return price
    spec = off.get("priceSpecification")
    specs = spec if isinstance(spec, list) else ([spec] if isinstance(spec, dict) else [])
    for s in specs:
        if isinstance(s, dict):
            sp = _safe_float(s.get("price") or s.get("minPrice"))
            if sp and sp > 1.0:
                return sp
    return None


def _extract_scoped_dom_price(soup: BeautifulSoup) -> Optional[float]:
    """Extract primary product price from scoped ecommerce containers (Magento/Woo/etc.)."""
    scope = (
        soup.select_one(".product-info-main")
        or soup.select_one(".summary.entry-summary")
        or soup.select_one(".product-essential")
        or soup.select_one(".variation-atc")
        or soup.select_one("[itemtype*='schema.org/Product']")
        or soup.select_one("main")
        or soup
    )
    cleaned = BeautifulSoup(str(scope), "html.parser")
    for junk in cleaned.select(".old-price, del, .related-products, .productCarousel, [class*='related'], [class*='upsell']"):
        junk.decompose()

    selectors = (
        ".webprice.main-price[data-price]",
        "[data-price-type='finalPrice']",
        "p.price span.woocommerce-Price-amount",
        "span.price > span.woocommerce-Price-amount",
        "[itemprop='price']",
        "[data-price-amount]",
        ".special-price .price",
        ".price-box .price",
    )
    for sel in selectors:
        for el in cleaned.select(sel):
            for attr in ("data-price", "data-price-amount", "content"):
                val = _safe_float(el.get(attr))
                if val and 1.0 < val < 100000:
                    return round(val, 2)
            txt = el.get_text(" ", strip=True)
            val = _safe_float(txt)
            if val and 1.0 < val < 100000:
                return round(val, 2)
    return None


def extract_product_metadata(html: str) -> Optional[dict]:
    """Extract price, condition, and title from Product JSON-LD, meta tags, or scoped DOM."""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception:
        soup = BeautifulSoup(html, "html.parser")

    dom_title = _extract_dom_title(soup)
    saw_oos_offer = False
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw = script.string or script.get_text() or ""
        if not raw.strip():
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            continue
        for prod in _walk_jsonld_products(parsed):
            offers = prod.get("offers")
            offer_list = (
                offers
                if isinstance(offers, list)
                else ([offers] if isinstance(offers, dict) else [])
            )
            for off in offer_list:
                if not isinstance(off, dict):
                    continue
                avail = str(off.get("availability") or "").lower()
                if any(tok in avail for tok in ("outofstock", "soldout", "discontinued")):
                    saw_oos_offer = True
                    continue
                price = _extract_offer_price(off)
                if price and price > 1.0:
                    cond_raw = str(off.get("itemCondition") or "").lower()
                    cond = (
                        "used"
                        if "used" in cond_raw
                        else (
                            "open_box"
                            if "refurb" in cond_raw or "open" in cond_raw
                            else "new"
                        )
                    )
                    img = prod.get("image")
                    if isinstance(img, list):
                        img = img[0] if img else ""
                    elif isinstance(img, dict):
                        img = img.get("url", "")
                    return {
                        "price": price,
                        "title": _enrich_product_title(prod.get("name") or "", dom_title),
                        "condition": cond,
                        "image_url": str(img or ""),
                    }

    if saw_oos_offer:
        return None

    for attr_name, attr_val in [
        ("property", "product:price:amount"),
        ("property", "og:price:amount"),
        ("itemprop", "price"),
    ]:
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            price = _safe_float(tag["content"])
            if price and price > 1.0:
                return {
                    "price": price,
                    "title": dom_title,
                    "condition": "new",
                    "image_url": "",
                }

    dom_price = _extract_scoped_dom_price(soup)
    if dom_price is not None and dom_title:
        return {
            "price": dom_price,
            "title": dom_title,
            "condition": "new",
            "image_url": "",
        }
    return None


@register_provider
class UniversalRetailProvider(BaseProvider):
    """Searches trusted retailers via direct JSON-LD, indexed highlights, and batch Exa fetch."""

    capabilities = ProviderCapabilities(
        name="universal_retail",
        display_name="Universal Retail (Search + JSON-LD + Exa)",
        market_type="retail",
        supports_geo=False,
        supports_shipping=False,
        requires_api_key=False,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=720,
        hot_interval_minutes=240,
    )

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        queries = (watch_item.search_queries or [watch_item.name])[:2]
        trusted = watch_item.trusted_retailers or []
        trusted_map: Dict[str, dict] = {}
        for tr in trusted:
            dom = (tr.get("domain") or "").lower().removeprefix("www.")
            if dom:
                trusted_map[dom] = tr

        candidate_urls: List[dict] = []
        seen_urls: set[str] = set()
        seen_domains: set[str] = set()
        calls = 0

        def _collect_hits(hits: List[dict[str, str]]) -> None:
            for h in hits:
                url = h["url"]
                lower_url = url.lower()
                if lower_url.endswith(".pdf") or any(seg in lower_url for seg in _SKIP_URL_SEGMENTS):
                    continue
                dom = _domain_of(url)
                if not dom or any(dom.endswith(s) for s in _SKIP_DOMAINS):
                    continue
                if not is_intermediary_domain(url) and is_non_retail_source_url(url):
                    continue
                if url not in seen_urls:
                    seen_urls.add(url)
                    seen_domains.add(dom)
                    candidate_urls.append({**h, "domain": dom})

        for q in queries:
            calls += 1
            if trusted_map:
                domains_slice = list(trusted_map.keys())[:4]
                site_filter = " OR ".join(f"site:{d}" for d in domains_slice)
                search_q = f"{q} ({site_filter})"
            else:
                search_q = f"{q} buy price"
            _collect_hits(await search_web(search_q, settings, max_results=6))

        # Per-domain targeted fallback for trusted retailers crowded out by OR queries.
        if trusted_map and queries:
            missing_domains = [
                d for d in trusted_map if not any(sd == d or sd.endswith("." + d) for sd in seen_domains)
            ]
            for dom in missing_domains[:8]:
                calls += 1
                site_target = _PRODUCT_SITE_HINTS.get(dom, dom)
                _collect_hits(
                    await search_web(f"site:{site_target} {queries[0]}", settings, max_results=2)
                )

        # Fetch likely product detail pages ahead of category/landing URLs.
        candidate_urls.sort(key=lambda c: _url_priority_key(c["url"]))

        listings_by_url: Dict[str, RawListing] = {}
        needs_exa_fetch: List[dict] = []
        blocked_reasons: Dict[str, str] = {}
        oos_domains: set[str] = set()

        async with httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        ) as client:
            async def _build_validated_listing(
                raw_url: str,
                title: str,
                price: float,
                condition: str,
                description: str,
                image_url: str = "",
                page_html: str = "",
                location_override: str = "",
                is_verified: bool = True,
            ) -> Optional[RawListing]:
                dom_local = _domain_of(raw_url)
                if is_intermediary_domain(dom_local):
                    resolved = await resolve_and_validate_url(raw_url, html=page_html, client=client)
                    if not resolved:
                        return None
                    final_url = resolved
                    dom_local = _domain_of(final_url)
                else:
                    final_url = clean_retailer_url(raw_url)
                trusted_match = _trusted_entry_for_domain(dom_local, trusted_map)
                loc = location_override or (trusted_match[1].get("name") if trusted_match else None) or dom_local
                ext_id = hashlib.sha1(final_url.encode("utf-8")).hexdigest()[:20]
                return RawListing(
                    provider="universal_retail",
                    external_id=ext_id,
                    url=final_url,
                    title=title,
                    price_usd=price,
                    shipping_usd=0.0,
                    condition=condition,
                    description=description[:400],
                    location_text=loc,
                    image_url=image_url,
                    market_type="retail",
                    is_verified=is_verified,
                )
            for idx, cand in enumerate(candidate_urls[:12]):
                if idx > 0:
                    await asyncio.sleep(0.25)
                url = cand["url"]
                dom = cand["domain"]
                try:
                    resp = await client.get(url)
                    if resp.status_code == 200:
                        if parse_stock_page(resp.text, url).in_stock is False:
                            oos_domains.add(dom)
                            continue
                        meta = extract_product_metadata(resp.text)
                        if meta:
                            listing = await _build_validated_listing(
                                url,
                                meta.get("title") or cand.get("title") or watch_item.name,
                                meta["price"],
                                meta.get("condition", "new"),
                                cand.get("snippet", ""),
                                image_url=meta.get("image_url", ""),
                                page_html=resp.text,
                            )
                            if listing:
                                listings_by_url[listing.url] = listing
                            continue
                        if is_intermediary_domain(dom):
                            # Do not fall back to snippet/Exa price if intermediary has no valid product metadata.
                            continue
                    elif resp.status_code in (403, 429, 503):
                        blocked_reasons[url] = f"HTTP {resp.status_code} anti-bot / access blocked"
                        cffi_res = await fetch_html_curl_cffi(url)
                        if cffi_res and cffi_res[0] == 200:
                            if parse_stock_page(cffi_res[1], url).in_stock is False:
                                blocked_reasons.pop(url, None)
                                oos_domains.add(dom)
                                continue
                            meta = extract_product_metadata(cffi_res[1])
                            if meta:
                                listing = await _build_validated_listing(
                                    url,
                                    meta.get("title") or cand.get("title") or watch_item.name,
                                    meta["price"],
                                    meta.get("condition", "new"),
                                    cand.get("snippet", ""),
                                    image_url=meta.get("image_url", ""),
                                    page_html=cffi_res[1],
                                )
                                if listing:
                                    listings_by_url[listing.url] = listing
                                blocked_reasons.pop(url, None)
                                continue
                except Exception as exc:
                    blocked_reasons[url] = f"Fetch error: {str(exc)[:100]}"

                # Step 2: Check if indexed search snippet already contains a valid price.
                snip_price = extract_price_from_text(
                    cand.get("snippet", ""), baseline_usd=watch_item.retail_baseline_usd
                )
                if snip_price is not None:
                    listing = await _build_validated_listing(
                        url,
                        cand.get("title") or watch_item.name,
                        snip_price,
                        "new",
                        cand.get("snippet", ""),
                        is_verified=False,
                    )
                    if listing:
                        listings_by_url[listing.url] = listing
                else:
                    needs_exa_fetch.append(cand)

            # Step 3: Batch-fetch remaining 403-blocked or JS-rendered pages via Exa MCP.
            if needs_exa_fetch:
                calls += 1
                exa_pages = await fetch_urls_exa([c["url"] for c in needs_exa_fetch])
                for cand in needs_exa_fetch:
                    url = cand["url"]
                    page = exa_pages.get(url)
                    if page:
                        exa_price = extract_price_from_text(
                            page.get("text", ""), baseline_usd=watch_item.retail_baseline_usd
                        )
                        if exa_price is not None:
                            listing = await _build_validated_listing(
                                url,
                                page.get("title") or cand.get("title") or watch_item.name,
                                exa_price,
                                "new",
                                page.get("text", ""),
                                is_verified=False,
                            )
                            if listing:
                                listings_by_url[listing.url] = listing

            # Step 3b: Browser fallback (uses remote chromium-webtop CDP if configured, else headless Chromium).
            has_cdp = bool(settings.chromium_cdp_url.strip())
            js_candidates = [
                c
                for c in needs_exa_fetch
                if c["url"] not in listings_by_url
                and _trusted_entry_for_domain(c["domain"], trusted_map) is not None
                and not is_intermediary_domain(c["domain"])
                and (has_cdp or ("403" not in blocked_reasons.get(c["url"], "") and "429" not in blocked_reasons.get(c["url"], "")))
            ][:3]
            if js_candidates and is_browser_available():
                try:
                    async_pw, using_patchright = get_async_playwright()
                    async with BROWSER_LOCK, async_pw() as p:
                        async with stealth_browser_session(p, cdp_url=settings.chromium_cdp_url) as (browser, _is_remote):
                            ctx = await browser.new_context(
                                viewport={"width": 1440, "height": 900},
                                timezone_id="America/Chicago",
                                locale="en-US",
                                user_agent=_USER_AGENT,
                            )
                            try:
                                if not using_patchright:
                                    await ctx.add_init_script(
                                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                                    )
                                page = await ctx.new_page()
                                for cand in js_candidates:
                                    url = cand["url"]
                                    try:
                                        resp = await page.goto(url, wait_until="domcontentloaded", timeout=18000)
                                        await asyncio.sleep(2.5)
                                        if resp and resp.status >= 400:
                                            continue
                                        html_body = await page.content()
                                        if parse_stock_page(html_body, url).in_stock is False:
                                            continue
                                        meta = extract_product_metadata(html_body)
                                        price = meta["price"] if meta else None
                                        title = (meta.get("title") if meta else "") or await page.title()
                                        if price is None:
                                            body_txt = await page.evaluate(
                                                "() => document.body ? document.body.innerText.slice(0, 3000) : ''"
                                            )
                                            price = extract_price_from_text(
                                                body_txt, baseline_usd=watch_item.retail_baseline_usd
                                            )
                                        if price is not None:
                                            listing = await _build_validated_listing(
                                                url,
                                                (title or cand.get("title") or watch_item.name)[:250],
                                                price,
                                                "new",
                                                cand.get("snippet", ""),
                                                image_url=meta.get("image_url", "") if meta else "",
                                                page_html=html_body,
                                            )
                                            if listing:
                                                listings_by_url[listing.url] = listing
                                                blocked_reasons.pop(url, None)
                                    except Exception as exc:
                                        logger.debug("UniversalRetail Chromium fallback failed for %s: %s", url, exc)
                            finally:
                                await ctx.close()
                except Exception as exc:
                    logger.debug("UniversalRetail Chromium launcher skipped: %s", exc)

            # Step 3c: Price-targeted snippet search (`$`) for remaining unresolved trusted domains.
            if trusted_map and queries:
                resolved_domains = {_domain_of(u) for u in listings_by_url}
                unresolved_trusted = [
                    d
                    for d in trusted_map
                    if not any(rd == d or rd.endswith("." + d) for rd in resolved_domains)
                ]
                for dom in unresolved_trusted[:4]:
                    calls += 1
                    site_target = _PRODUCT_SITE_HINTS.get(dom, dom)
                    snip_hits = await search_web(f'site:{site_target} {queries[0]} "$"', settings, max_results=2)
                    for h in snip_hits:
                        h_url = h.get("url") or ""
                        if not h_url or h_url in listings_by_url:
                            continue
                        sp = extract_price_from_text(
                            f"{h.get('title', '')} {h.get('snippet', '')}",
                            baseline_usd=watch_item.retail_baseline_usd,
                        )
                        if sp is not None:
                            listing = await _build_validated_listing(
                                h_url,
                                h.get("title") or watch_item.name,
                                sp,
                                "new",
                                h.get("snippet", ""),
                                is_verified=False,
                            )
                            if listing:
                                listings_by_url[listing.url] = listing
                                break

            # Step 4: Optional SerpApi Google Shopping results when SERPAPI_KEY is configured.
            if settings.serpapi_key and queries:
                calls += 1
                shop_rows = await search_google_shopping_serpapi(
                    queries[0], settings.serpapi_key, max_results=6
                )
                for row in shop_rows:
                    url = row.get("link") or row.get("product_link") or ""
                    price = _safe_float(row.get("extracted_price") or row.get("price"))
                    if not url or not price:
                        continue
                    listing = await _build_validated_listing(
                        url,
                        row.get("title") or watch_item.name,
                        price,
                        "new",
                        row.get("snippet") or "",
                        image_url=row.get("thumbnail") or "",
                        location_override=row.get("source") or "",
                    )
                    if listing:
                        listings_by_url.setdefault(listing.url, listing)

        # Step 5: Only record gaps for trusted retailers where ALL resolution methods failed.
        resolved_domains = {_domain_of(u) for u in listings_by_url}
        gaps: Dict[str, dict] = {}
        for cand in candidate_urls:
            url = cand["url"]
            dom = cand["domain"]
            trusted_match = _trusted_entry_for_domain(dom, trusted_map)
            if (
                clean_retailer_url(url) in listings_by_url
                or url in listings_by_url
                or trusted_match is None
                or is_intermediary_domain(dom)
            ):
                continue
            trusted_dom, trusted_entry = trusted_match
            handled_doms = resolved_domains | oos_domains
            if any(rd == trusted_dom or rd.endswith("." + trusted_dom) for rd in handled_doms):
                continue
            retailer_name = trusted_entry.get("name") or trusted_dom
            gaps[trusted_dom] = {
                "domain": trusted_dom,
                "retailer_name": retailer_name,
                "recommended_by": "universal_retail_crawl",
                "reason": blocked_reasons.get(url)
                or "No Product JSON-LD or structured price tags found",
                "sample_item": watch_item.name,
            }

        return ProviderResult(
            listings=list(listings_by_url.values()),
            gaps=list(gaps.values()),
            api_calls=calls,
        )

"""Live vendor-page verification gate to confirm deal URLs, stock status, titles, and prices."""

from __future__ import annotations

import logging
import re
from typing import Optional, Tuple

import httpx

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import RawListing
from argos.providers.browser_utils import fetch_html_curl_cffi
from argos.providers.link_resolver import (
    DEAD_STATUS_CODES,
    clean_retailer_url,
    domain_of,
    is_non_retail_source_url,
    resolve_and_validate_url,
)
from argos.providers.stock_page import parse_stock_page
from argos.providers.universal_retail import extract_price_from_text, extract_product_metadata
from argos.scoring import EvaluationResult, evaluate_listing

logger = logging.getLogger(__name__)

_STRICT_VERIFY_PROVIDERS = frozenset({"slickdeals", "woot", "universal_retail"})
_DEDICATED_STORE_PROVIDERS = frozenset(
    {"autozone", "homedepot", "holley_refurb", "salterracing", "bestbuy_browser", "costco_browser"}
)
_SECONDHAND_VERIFY_PROVIDERS = frozenset({"craigslist", "ebay"})
_EXEMPT_PROVIDERS = frozenset({"stock_page", "facebook_browser"})

_DEAD_PAGE_MARKERS = (
    "<title>404",
    "404 not found",
    "page not found",
    "we're sorry, we couldn't find",
    "item is no longer available",
    "this product is no longer available",
    "this posting has been deleted",
    "this posting has expired",
    "posting has been removed",
    "this listing was ended",
    "this listing has ended",
    "listing has ended",
    "sold out",
    "currently unavailable",
    "deal has expired",
    "this deal is expired",
)


def _looks_dead(status: int, html: str = "") -> bool:
    if status in DEAD_STATUS_CODES:
        return True
    if html:
        head = html[:4000].lower()
        return any(m in head for m in _DEAD_PAGE_MARKERS)
    return False


def _extract_vendor_price(html: str, final_url: str, baseline_usd: Optional[float]) -> tuple[Optional[float], str, Optional[bool]]:
    """Extract live price, title, and stock status from fetched vendor product HTML."""
    stock = parse_stock_page(html, final_url)
    meta = extract_product_metadata(html)
    price: Optional[float] = None
    title = ""
    if meta:
        price = float(meta["price"]) if meta.get("price") else None
        title = str(meta.get("title") or "").strip()
    if price is None and stock.price_usd is not None:
        price = float(stock.price_usd)
    if not title and stock.title:
        title = stock.title.strip()
    if price is None:
        price = extract_price_from_text(html, baseline_usd=baseline_usd)
    return price, title, stock.in_stock


async def fetch_vendor_page_html(
    url: str,
    client: Optional[httpx.AsyncClient] = None,
) -> tuple[int, str, str]:
    """Fetch a vendor product page via httpx (with curl_cffi fallback on bot challenges)."""
    clean_url = (url or "").strip()
    if not clean_url.startswith(("http://", "https://")):
        return 0, "", clean_url

    owns = client is None
    if owns:
        client = httpx.AsyncClient(
            timeout=10.0,
            follow_redirects=True,
            headers={
                "User-Agent": (
                    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
                ),
                "Accept-Language": "en-US,en;q=0.9",
            },
        )
    try:
        try:
            resp = await client.get(clean_url, follow_redirects=True)
            final_url = str(resp.url)
            if resp.status_code == 200:
                return 200, resp.text, final_url
            if resp.status_code in DEAD_STATUS_CODES:
                return resp.status_code, resp.text, final_url
            if resp.status_code in (403, 429, 503):
                cffi = await fetch_html_curl_cffi(clean_url, timeout=10.0)
                if cffi:
                    return cffi[0], cffi[1], final_url
            return resp.status_code, resp.text, final_url
        except (httpx.HTTPError, ValueError):
            cffi = await fetch_html_curl_cffi(clean_url, timeout=10.0)
            if cffi:
                return cffi[0], cffi[1], clean_url
            return 0, "", clean_url
    finally:
        if owns:
            await client.aclose()


async def verify_deal_at_vendor(
    raw: RawListing,
    watch_item: WatchItem,
    eval_res: EvaluationResult,
    settings: Settings,
    client: Optional[httpx.AsyncClient] = None,
) -> Tuple[bool, str, EvaluationResult]:
    """Validate a candidate deal's URL, availability, product match, and price directly on the vendor site."""
    if not eval_res.passed:
        return False, eval_res.reason, eval_res

    if raw.provider in _EXEMPT_PROVIDERS:
        return True, eval_res.reason, eval_res

    if raw.provider == "reddit_classifieds" and raw.market_type == "secondhand":
        dom = domain_of(raw.url or "")
        if dom == "reddit.com" or dom.endswith(".reddit.com"):
            return True, eval_res.reason, eval_res

    strict_required = (
        (raw.provider in _STRICT_VERIFY_PROVIDERS)
        or (raw.provider == "reddit_classifieds")
        or (not getattr(raw, "is_verified", True))
    )

    target_url = (raw.url or "").strip()
    if not target_url.startswith(("http://", "https://")):
        raw.is_verified = False
        return False, "vendor_missing_url", EvaluationResult(False, eval_res.landed_cost_usd, 0.0, "vendor_missing_url")

    resolved = await resolve_and_validate_url(target_url, client=client)
    if resolved:
        target_url = resolved
    if raw.provider not in _SECONDHAND_VERIFY_PROVIDERS and is_non_retail_source_url(target_url):
        raw.is_verified = False
        return False, "vendor_non_retail_destination", EvaluationResult(False, eval_res.landed_cost_usd, 0.0, "vendor_non_retail_destination")

    status, html, final_url = await fetch_vendor_page_html(target_url, client=client)
    final_clean = clean_retailer_url(final_url or target_url)
    if raw.provider not in _SECONDHAND_VERIFY_PROVIDERS and is_non_retail_source_url(final_clean):
        raw.is_verified = False
        return False, "vendor_non_retail_redirect", EvaluationResult(False, eval_res.landed_cost_usd, 0.0, "vendor_non_retail_redirect")

    if _looks_dead(status, html):
        raw.is_verified = False
        return False, f"vendor_dead_page:{status}", EvaluationResult(False, eval_res.landed_cost_usd, 0.0, f"vendor_dead_page:{status}")

    if status != 200 or not html:
        if not strict_required and (
            raw.provider in _DEDICATED_STORE_PROVIDERS or raw.provider in _SECONDHAND_VERIFY_PROVIDERS
        ) and getattr(raw, "is_verified", True):
            # Dedicated storefront / eBay API already validated this URL; allow WAF challenge on plain httpx
            raw.url = final_clean
            return True, eval_res.reason, eval_res
        raw.is_verified = False
        reason = f"vendor_unverified_http:{status or 'unreachable'}"
        return False, reason, EvaluationResult(False, eval_res.landed_cost_usd, 0.0, reason)

    vendor_price, vendor_title, in_stock = _extract_vendor_price(
        html, final_clean, baseline_usd=watch_item.retail_baseline_usd
    )

    if in_stock is False:
        raw.is_verified = False
        return False, "vendor_out_of_stock", EvaluationResult(False, eval_res.landed_cost_usd, 0.0, "vendor_out_of_stock")

    if raw.provider in _SECONDHAND_VERIFY_PROVIDERS:
        # Secondhand pages are checked for liveness and title match without overwriting asking price from body text.
        if vendor_title and len(vendor_title) >= 4:
            title_check = RawListing(
                provider=raw.provider,
                external_id=raw.external_id,
                url=final_clean,
                title=vendor_title[:250],
                price_usd=raw.price_usd,
                shipping_usd=raw.shipping_usd,
                condition=raw.condition,
                description=raw.description,
                location_text=raw.location_text,
                market_type=raw.market_type,
                is_verified=True,
            )
            re_title = evaluate_listing(title_check, watch_item, settings)
            if not re_title.passed:
                raw.is_verified = False
                reason = f"vendor_page_rejected:{re_title.reason}"
                return False, reason, EvaluationResult(False, re_title.landed_cost_usd, re_title.deal_score, reason)
        raw.url = final_clean
        return True, f"{eval_res.reason} [live link verified]", eval_res

    if vendor_price is None or vendor_price <= 0:
        if strict_required:
            raw.is_verified = False
            return False, "vendor_price_not_confirmed", EvaluationResult(False, eval_res.landed_cost_usd, 0.0, "vendor_price_not_confirmed")
        raw.url = final_clean
        return True, eval_res.reason, eval_res

    claimed_price = float(raw.price_usd or 0.0)
    if raw.provider in ("slickdeals", "reddit_classifieds") and claimed_price > 0 and vendor_price > claimed_price * 1.15:
        raw.is_verified = False
        reason = f"vendor_price_mismatch:${vendor_price:.2f}_vs_claimed_${claimed_price:.2f}"
        return False, reason, EvaluationResult(False, vendor_price + float(raw.shipping_usd or 0.0), 0.0, reason)

    # Sync listing with live verified vendor truth and re-evaluate against item targets & tokens.
    raw.url = final_clean
    raw.price_usd = round(float(vendor_price), 2)
    raw.is_verified = True
    if vendor_title and len(vendor_title) >= 4:
        # Check vendor page's real title against tokens/negatives alongside the candidate listing title.
        title_check = RawListing(
            provider=raw.provider,
            external_id=raw.external_id,
            url=final_clean,
            title=vendor_title[:250],
            price_usd=raw.price_usd,
            shipping_usd=raw.shipping_usd,
            condition=raw.condition,
            description=raw.description,
            location_text=domain_of(final_clean) or raw.location_text,
            market_type=raw.market_type,
            is_verified=True,
        )
        re_title = evaluate_listing(title_check, watch_item, settings)
        if not re_title.passed:
            raw.is_verified = False
            reason = f"vendor_page_rejected:{re_title.reason}"
            return False, reason, EvaluationResult(False, re_title.landed_cost_usd, re_title.deal_score, reason)
        raw.description = f"{vendor_title[:180]} | {raw.description}".strip(" |")[:400]

    re_eval = evaluate_listing(raw, watch_item, settings)
    if not re_eval.passed:
        return False, re_eval.reason, re_eval

    return True, re_eval.reason, EvaluationResult(
        True,
        re_eval.landed_cost_usd,
        re_eval.deal_score,
        f"{re_eval.reason} [vendor verified]",
        matched_bundle=re_eval.matched_bundle,
        matched_bundle_names=re_eval.matched_bundle_names,
        effective_target_usd=re_eval.effective_target_usd,
    )

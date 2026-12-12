"""Slickdeals RSS deal aggregator provider with expiry, freshness, and merchant-link verification."""

import email.utils
import hashlib
import logging
import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional
from urllib.parse import urlencode, urlparse

import httpx
from bs4 import BeautifulSoup

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import BaseProvider, ProviderCapabilities, ProviderResult, RawListing
from argos.providers.browser_utils import fetch_html_curl_cffi
from argos.providers.link_resolver import (
    DEAD_STATUS_CODES,
    clean_retailer_url,
    domain_of,
    extract_outbound_retailer_candidates,
    is_non_retail_source_url,
    resolve_and_validate_url,
)
from argos.providers.registry import register_provider
from argos.providers.stock_page import parse_stock_page
from argos.providers.universal_retail import extract_price_from_text, extract_product_metadata

logger = logging.getLogger(__name__)

_DEFAULT_MAX_AGE_DAYS = 14
_EXPIRED_THREAD_PATTERNS = (
    r"this deal has expired",
    r"deal has expired",
    r"deal is expired",
    r"expired\s+deal",
    r'"isExpired"\s*:\s*true',
    r'class="[^"]*\bexpired\b[^"]*"',
)
_OOS_MERCHANT_PATTERNS = (
    r"\bout of stock\b",
    r"\bsold out\b",
    r"\bno longer available\b",
    r"\bcurrently unavailable\b",
    r"\bpage not found\b",
)


def _extract_price(title: str, desc: str = "") -> Optional[float]:
    for text in (title, desc):
        m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", text or "")
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                continue
    return None


def _is_expired_url(url: str) -> bool:
    path = urlparse(url or "").path.lower()
    return "/e/" in path


def _is_fresh_pubdate(pub_date: str, max_age_days: int = _DEFAULT_MAX_AGE_DAYS) -> bool:
    if not pub_date:
        return True
    try:
        dt = email.utils.parsedate_to_datetime(pub_date.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        age = datetime.now(timezone.utc) - dt.astimezone(timezone.utc)
        return age <= timedelta(days=max_age_days)
    except Exception:
        return True


def is_slickdeals_thread_expired(html: str) -> bool:
    """Detect expired deal banners or badges inside a Slickdeals thread page."""
    lower = (html or "").lower()
    return any(re.search(pat, lower) for pat in _EXPIRED_THREAD_PATTERNS)


def extract_merchant_url_from_thread(html: str) -> Optional[str]:
    """Find the primary outbound merchant or Slickdeals click-redirect link in a thread."""
    soup = BeautifulSoup(html or "", "html.parser")
    for sel in ("a.dealDetails__buyButton", "a[data-click-location='buyNow']", "a[href*='slickdeals.net/click']", "a[href*='u2=']"):
        el = soup.select_one(sel)
        if el and el.get("href"):
            href = str(el["href"]).strip()
            if href.startswith("/"):
                return f"https://slickdeals.net{href}"
            if href.startswith("http"):
                return href
    return None


def parse_slickdeals_rss(xml_text: str, max_age_days: int = _DEFAULT_MAX_AGE_DAYS) -> List[RawListing]:
    """Parse Slickdeals RSS XML, dropping /e/ expired URLs and stale threads."""
    root = ET.fromstring(xml_text)
    results: List[RawListing] = []
    seen: set[str] = set()
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        desc = (item.findtext("description") or "").strip()
        pub_date = (item.findtext("pubDate") or "").strip()
        if not title or not link:
            continue
        if _is_expired_url(link):
            continue
        if not _is_fresh_pubdate(pub_date, max_age_days=max_age_days):
            continue
        ext_id = hashlib.sha1(guid.encode("utf-8")).hexdigest()[:20]
        if ext_id in seen:
            continue
        price = _extract_price(title, desc)
        if price is None:
            continue
        seen.add(ext_id)
        results.append(
            RawListing(
                provider="slickdeals",
                external_id=ext_id,
                url=link,
                title=title,
                price_usd=price,
                condition="new",
                description=re.sub(r"<[^>]+>", " ", desc)[:400],
                market_type="retail",
            )
        )
    return results


@register_provider
class SlickdealsProvider(BaseProvider):
    """Monitors Slickdeals search RSS feeds and verifies threads are not expired/404."""

    capabilities = ProviderCapabilities(
        name="slickdeals",
        display_name="Slickdeals RSS",
        market_type="aggregator",
        supports_geo=False,
        supports_shipping=False,
        requires_api_key=False,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=180,
        hot_interval_minutes=60,
        excluded_categories=("firearms",),
    )

    async def _verify_live_deal(self, client: httpx.AsyncClient, listing: RawListing) -> bool:
        """Fetch thread page, resolve outbound merchant link, and validate live price & stock on the vendor site."""
        try:
            resp = await client.get(listing.url)
            thread_status = resp.status_code
            thread_html = resp.text if thread_status == 200 else ""
            if thread_status != 200 and thread_status not in (404, 410):
                cffi_t = await fetch_html_curl_cffi(listing.url, timeout=10.0)
                if cffi_t and cffi_t[0] == 200:
                    thread_status = 200
                    thread_html = cffi_t[1]

            if thread_status != 200 or not thread_html:
                listing.is_verified = False
                return False
            if is_slickdeals_thread_expired(thread_html):
                listing.is_verified = False
                return False

            candidates: List[str] = []
            primary = extract_merchant_url_from_thread(thread_html)
            if primary:
                candidates.append(primary)
            for c in extract_outbound_retailer_candidates(thread_html, source_url=listing.url):
                if c not in candidates:
                    candidates.append(c)

            merchant_url: Optional[str] = None
            for cand_u in candidates[:5]:
                resolved = await resolve_and_validate_url(cand_u, client=client)
                if resolved and not is_non_retail_source_url(resolved):
                    merchant_url = resolved
                    break

            if not merchant_url:
                listing.is_verified = False
                return False

            m_resp = await client.get(merchant_url)
            m_status = m_resp.status_code
            m_html = m_resp.text if m_status == 200 else ""
            final_url = clean_retailer_url(str(m_resp.url) or merchant_url)
            if m_status in (403, 429, 503):
                cffi_m = await fetch_html_curl_cffi(final_url, timeout=10.0)
                if cffi_m:
                    m_status, m_html = cffi_m[0], cffi_m[1]

            if m_status in DEAD_STATUS_CODES or m_status != 200 or not m_html or is_non_retail_source_url(final_url):
                listing.is_verified = False
                return False

            m_head = m_html[:8000].lower()
            if any(re.search(p, m_head) for p in _OOS_MERCHANT_PATTERNS):
                listing.is_verified = False
                return False

            stock = parse_stock_page(m_html, final_url)
            if stock.in_stock is False:
                listing.is_verified = False
                return False

            meta = extract_product_metadata(m_html)
            vendor_price: Optional[float] = (
                float(meta["price"]) if meta and meta.get("price") else stock.price_usd
            )
            if vendor_price is None:
                vendor_price = extract_price_from_text(m_html)

            if vendor_price is None or vendor_price <= 0:
                listing.is_verified = False
                return False

            if listing.price_usd and vendor_price > float(listing.price_usd) * 1.15:
                listing.is_verified = False
                return False

            listing.price_usd = round(float(vendor_price), 2)
            listing.url = final_url
            listing.location_text = domain_of(final_url) or listing.location_text
            listing.is_verified = True
            return True
        except Exception as exc:
            logger.debug("Slickdeals thread verify failed for %s: %s", listing.url, exc)
            listing.is_verified = False
            return False

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        queries = (watch_item.search_queries or [watch_item.name])[:3]
        seen: Dict[str, RawListing] = {}
        calls = 0

        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
        ) as client:
            for q in queries:
                calls += 1
                params = urlencode(
                    {
                        "mode": "frontpage",
                        "searcharea": "deals",
                        "searchin": "first",
                        "rss": "1",
                        "q": q,
                    }
                )
                url = f"https://slickdeals.net/newsearch.php?{params}"
                try:
                    resp = await client.get(url)
                    resp.raise_for_status()
                    candidates = parse_slickdeals_rss(resp.text)
                except Exception as exc:
                    logger.debug("Slickdeals RSS query %r failed: %s", q, exc)
                    continue

                for cand in candidates:
                    if cand.external_id in seen:
                        continue
                    if await self._verify_live_deal(client, cand):
                        seen[cand.external_id] = cand

        return ProviderResult(listings=list(seen.values()), api_calls=calls)

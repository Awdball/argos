"""Human-paced stealth browser provider for Walmart via chromium-webtop CDP."""

import asyncio
import hashlib
import logging
import random
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import BaseProvider, ProviderCapabilities, ProviderResult, RawListing
from argos.providers.browser_utils import (
    BROWSER_LOCK,
    get_async_playwright,
    is_browser_available,
    record_browser_domain_challenge,
    record_browser_domain_success,
    stealth_browser_session,
    wait_or_check_browser_domain,
)
from argos.providers.registry import register_provider

logger = logging.getLogger(__name__)

_PRICE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{1,2})?)")
_ITEM_ID_RE = re.compile(r"/ip/(?:[^/]+/)?(\d{5,15})")

_EXTRACT_WALMART_JS = """() => {
  const out = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/ip/"]')) {
    const href = (a.getAttribute('href') || '').trim();
    if (!href || seen.has(href)) continue;
    seen.add(href);
    const card = a.closest('[data-item-id], div[role="group"], li, section, article') || a.parentElement?.parentElement;
    const text = (card ? card.innerText : a.innerText) || '';
    const imgEl = card ? card.querySelector('img') : null;
    const img = imgEl ? (imgEl.getAttribute('src') || '') : '';
    const id = card ? (card.getAttribute('data-item-id') || '') : '';
    out.push({href, text: text.slice(0, 500), img, id});
    if (out.length >= 20) break;
  }
  return out;
}"""


def _is_blocked_page(title: str, body_text: str) -> bool:
    lower_title = (title or "").lower()
    lower_body = (body_text or "")[:1500].lower()
    if "access denied" in lower_title or "robot or human" in lower_title:
        return True
    return any(
        tok in lower_body
        for tok in ("verify you are human", "robot or human", "unusual traffic", "press & hold")
    )


def parse_walmart_cards(cards: List[Dict[str, Any]]) -> List[RawListing]:
    """Normalize extracted Walmart product cards into RawListing objects."""
    listings: List[RawListing] = []
    seen: set[str] = set()
    for card in cards:
        href = str(card.get("href") or "").strip()
        if not href or "/ip/" not in href:
            continue
        full_url = href if href.startswith("http") else f"https://www.walmart.com{href}"
        full_url = full_url.split("?", 1)[0]
        item_id = str(card.get("id") or "").strip()
        if not item_id:
            m = _ITEM_ID_RE.search(full_url)
            item_id = m.group(1) if m else hashlib.sha1(full_url.encode("utf-8")).hexdigest()[:16]
        if item_id in seen:
            continue

        text = str(card.get("text") or "").strip()
        lower_text = text.lower()
        if any(tok in lower_text for tok in ("out of stock", "currently unavailable")):
            continue

        lines = [
            ln.strip()
            for ln in text.splitlines()
            if ln.strip()
            and ln.strip().lower()
            not in ("sponsored", "add", "options", "pickup", "delivery", "shipping", "best seller", "popular pick")
            and "people's carts" not in ln.lower()
        ]
        if not lines:
            continue

        # Pick the longest descriptive line as title (skip short price/badge lines).
        title = ""
        for ln in lines:
            if ln.startswith("$") or ln.lower().startswith(("current price", "now $", "was $", "save ")):
                continue
            if len(ln) >= 8:
                title = ln
                break
        if not title:
            title = lines[0]

        price_usd: Optional[float] = None
        for ln in lines:
            ll = ln.lower()
            if ll.startswith(("was ", "save ", "from $", "reg ")):
                continue
            pm = _PRICE_RE.search(ln)
            if pm:
                try:
                    val = float(pm.group(1).replace(",", ""))
                    if val > 1.0:
                        price_usd = val
                        break
                except ValueError:
                    continue
        if price_usd is None:
            continue

        seen.add(item_id)
        listings.append(
            RawListing(
                provider="walmart_browser",
                external_id=item_id,
                url=full_url,
                title=title[:220],
                price_usd=price_usd,
                shipping_usd=0.0,
                condition="new",
                description=text[:400],
                location_text="Walmart",
                image_url=str(card.get("img") or ""),
                market_type="retail",
                is_verified=True,
            )
        )
    return listings


@register_provider
class WalmartBrowserProvider(BaseProvider):
    """Walmart product/price search via chromium-webtop CDP."""

    capabilities = ProviderCapabilities(
        name="walmart_browser",
        display_name="Walmart (Browser)",
        market_type="retail",
        categories=("*",),
        excluded_categories=("firearms", "pc_gaming"),
        supports_geo=False,
        supports_shipping=True,
        requires_api_key=False,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=720,
        hot_interval_minutes=240,
    )

    def is_configured(self, settings: Settings) -> bool:
        return bool(
            getattr(settings, "enable_walmart_browser", True)
            and settings.chromium_cdp_url.strip()
            and is_browser_available()
        )

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        if not self.is_configured(settings):
            return ProviderResult(error="walmart_browser disabled or CDP unavailable")
        pace_err = await wait_or_check_browser_domain("walmart.com")
        if pace_err:
            return ProviderResult(error=pace_err)
        queries = (watch_item.search_queries or [watch_item.name])[:1]
        async_pw, _ = get_async_playwright()
        if async_pw is None:
            return ProviderResult(error="playwright not installed")

        all_listings: List[RawListing] = []
        seen_ids: set[str] = set()
        calls = 0

        async with BROWSER_LOCK, async_pw() as p:
            try:
                async with stealth_browser_session(
                    p, cdp_url=settings.chromium_cdp_url
                ) as (browser, is_remote):
                    ctx = (
                        browser.contexts[0]
                        if (is_remote and browser.contexts)
                        else await browser.new_context()
                    )
                    for q in queries:
                        calls += 1
                        page = await ctx.new_page()
                        try:
                            url = f"https://www.walmart.com/search?q={quote_plus(q)}"
                            await page.goto(url, wait_until="domcontentloaded", timeout=25000)
                            await asyncio.sleep(random.uniform(3.0, 4.5))
                            title = await page.title()
                            body = await page.inner_text("body")
                            if _is_blocked_page(title, body):
                                record_browser_domain_challenge("walmart.com")
                                return ProviderResult(
                                    listings=all_listings,
                                    api_calls=calls,
                                    error="Walmart served robot/human challenge",
                                )
                            cards = await page.evaluate(_EXTRACT_WALMART_JS)
                            for lst in parse_walmart_cards(cards or []):
                                if lst.external_id not in seen_ids:
                                    seen_ids.add(lst.external_id)
                                    all_listings.append(lst)
                            record_browser_domain_success("walmart.com")
                        finally:
                            try:
                                await asyncio.wait_for(page.close(), timeout=8.0)
                            except Exception:
                                pass
            except Exception as exc:
                logger.warning("walmart_browser error for %s: %s", watch_item.name, exc)
                return ProviderResult(listings=all_listings, api_calls=calls, error=str(exc))

        return ProviderResult(listings=all_listings, api_calls=calls)

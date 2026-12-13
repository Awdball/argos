"""Human-paced stealth browser provider for Costco."""

import asyncio
import hashlib
import importlib.util
import logging
import random
import re
import shutil
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import BaseProvider, ProviderCapabilities, ProviderResult, RawListing
from argos.providers.browser_utils import (
    BROWSER_LOCK,
    get_async_playwright,
    is_browser_available,
    stealth_browser_session,
)
from argos.providers.registry import register_provider
from argos.providers.web_search import search_web

logger = logging.getLogger(__name__)

_PRICE_RE = re.compile(r"\$\s*([\d,]+(?:\.\d{1,2})?)")
_ITEM_URL_RE = re.compile(r"\.product\.(\d+)\.html")

_STEALTH_INIT_JS = """
Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
Object.defineProperty(navigator, 'languages', { get: () => ['en-US', 'en'] });
window.chrome = window.chrome || { runtime: {} };
"""


def parse_costco_cards(cards: List[Dict[str, Any]]) -> List[RawListing]:
    """Normalize extracted Costco search result cards into RawListing objects."""
    listings: List[RawListing] = []
    seen: set[str] = set()
    for card in cards:
        href = str(card.get("href") or "").strip()
        if not href:
            continue
        full_url = href if href.startswith("http") else f"https://www.costco.com{href}"
        m = _ITEM_URL_RE.search(full_url)
        ext_id = m.group(1) if m else hashlib.sha1(full_url.encode("utf-8")).hexdigest()[:16]
        if ext_id in seen:
            continue

        text = str(card.get("text") or "").strip()
        lower_text = text.lower()
        if any(tok in lower_text for tok in ("out of stock", "sold out")):
            continue

        lines = [
            ln.strip()
            for ln in text.splitlines()
            if ln.strip() and ln.strip().lower() not in ("compare", "member only", "online-only")
        ]
        if not lines:
            continue

        title = lines[0]
        price_usd: Optional[float] = None
        for ln in lines:
            ll = ln.lower()
            if ll.startswith(("(", "after $", "save $")):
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

        seen.add(ext_id)
        listings.append(
            RawListing(
                provider="costco_browser",
                external_id=ext_id,
                url=full_url,
                title=title[:250],
                price_usd=price_usd,
                shipping_usd=0.0,
                condition="new",
                description=" | ".join(lines[1:4])[:400],
                location_text="Costco",
                image_url=str(card.get("image_url") or ""),
                market_type="retail",
            )
        )
    return listings


@register_provider
class CostcoBrowserProvider(BaseProvider):
    """Human-paced Chromium browser search for Costco retail deals."""

    capabilities = ProviderCapabilities(
        name="costco_browser",
        display_name="Costco (Human-Paced Browser)",
        market_type="retail",
        supports_geo=False,
        supports_shipping=True,
        requires_api_key=False,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=360,
        hot_interval_minutes=90,
        excluded_categories=("firearms",),
    )

    def is_configured(self, settings: Settings) -> bool:
        return bool(settings.enable_costco_browser and is_browser_available())

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        if not self.is_configured(settings):
            return ProviderResult(listings=[], api_calls=0)

        async_pw, using_patchright = get_async_playwright()

        queries = (watch_item.search_queries or [watch_item.name])[:2]
        seen: Dict[str, RawListing] = {}
        calls = 0

        async with BROWSER_LOCK, async_pw() as p:
            async with stealth_browser_session(p, cdp_url=settings.chromium_cdp_url) as (browser, _is_remote):
                ctx_kwargs: Dict[str, Any] = {
                    "viewport": {"width": 1440, "height": 900},
                    "timezone_id": "America/Chicago",
                    "locale": "en-US",
                }
                if not _is_remote:
                    ctx_kwargs["user_agent"] = (
                        "Mozilla/5.0 (X11; Linux x86_64) "
                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                        "Chrome/131.0.0.0 Safari/537.36"
                    )
                context = await browser.new_context(**ctx_kwargs)
                try:
                    if not using_patchright and not _is_remote:
                        await context.add_init_script(_STEALTH_INIT_JS)
                    page = await context.new_page()

                    # Warm homepage cookies so deep-linked /s?keyword= requests don't cold-abort.
                    try:
                        await page.goto("https://www.costco.com/", wait_until="domcontentloaded", timeout=20000)
                        await asyncio.sleep(random.uniform(1.5, 2.5))
                    except Exception as warm_exc:
                        logger.debug("Costco homepage warm-up failed (continuing): %s", warm_exc)

                    for idx, q in enumerate(queries):
                        if idx > 0:
                            await asyncio.sleep(random.uniform(2.5, 4.5))
                        calls += 1
                        search_url = f"https://www.costco.com/s?keyword={quote_plus(q)}"
                        try:
                            try:
                                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                            except Exception as nav_exc:
                                if "ERR_ABORTED" in str(nav_exc):
                                    await page.goto(search_url, wait_until="commit", timeout=25000)
                                else:
                                    raise
                            await asyncio.sleep(random.uniform(4.0, 5.5))

                            cards = await page.evaluate(
                                """() => {
                                    const links = Array.from(document.querySelectorAll('a[href*=".product."]'));
                                    const seenHref = new Set();
                                    const out = [];
                                    for (const a of links) {
                                        const href = a.getAttribute('href') || '';
                                        if (!href || seenHref.has(href)) continue;
                                        const card = a.closest('[data-testid*="ProductTile"], .product-tile-set, .product, div') || a;
                                        const text = (card.innerText || a.innerText || '').trim();
                                        if (!text.includes('$')) continue;
                                        seenHref.add(href);
                                        const img = card.querySelector('img');
                                        out.push({
                                            href,
                                            text,
                                            image_url: img ? (img.getAttribute('src') || '') : ''
                                        });
                                        if (out.length >= 20) break;
                                    }
                                    return out;
                                }"""
                            )
                            for item in parse_costco_cards(cards):
                                seen.setdefault(item.external_id, item)
                        except Exception as exc:
                            logger.warning("Costco browser query %r failed: %s", q, exc)
                finally:
                    try:
                        await asyncio.wait_for(context.close(), timeout=10.0)
                    except Exception as close_exc:
                        logger.debug("Costco context close timed out or failed: %s", close_exc)

        if not seen and queries:
            for q in queries[:1]:
                hits = await search_web(f"site:costco.com {q}", settings, max_results=5)
                for h in hits:
                    u = str(h.get("url") or "")
                    if "costco.com" not in u or ".product." not in u:
                        continue
                    snippet = f"{h.get('title', '')}\n{h.get('snippet', '')}"
                    for raw_l in parse_costco_cards([{"href": u, "text": snippet}]):
                        raw_l.is_verified = False
                        seen.setdefault(raw_l.external_id, raw_l)

        return ProviderResult(listings=list(seen.values()), api_calls=calls)

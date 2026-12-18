"""Stealth browser + multimodal OCR provider for Target via chromium-webtop CDP."""

import asyncio
import hashlib
import logging
import random
import re
from typing import Any, Dict, List, Optional
from urllib.parse import quote_plus

from argos.config import Settings
from argos.models import WatchItem
from argos.ollama_client import chat_vision_json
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
_TCIN_RE = re.compile(r"/-/A-(\d{6,12})")

_EXTRACT_TARGET_JS = """() => {
  const out = [];
  const seen = new Set();
  for (const a of document.querySelectorAll('a[href*="/p/"]')) {
    const href = (a.getAttribute('href') || '').trim();
    if (!href || seen.has(href)) continue;
    let node = a.parentElement;
    let cardText = '';
    for (let i = 0; i < 6 && node; i++) {
      const t = (node.innerText || '').trim();
      if (t.includes('$') && t.length <= 900) {
        cardText = t;
        break;
      }
      node = node.parentElement;
    }
    if (!cardText) continue;
    seen.add(href);
    const imgEl = node ? node.querySelector('img') : null;
    out.push({
      href,
      text: cardText.slice(0, 500),
      img: imgEl ? (imgEl.getAttribute('src') || '') : '',
    });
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


def parse_target_cards(cards: List[Dict[str, Any]]) -> List[RawListing]:
    """Normalize extracted Target product cards into RawListing objects."""
    listings: List[RawListing] = []
    seen: set[str] = set()
    for card in cards:
        href = str(card.get("href") or "").strip()
        if not href or "/p/" not in href:
            continue
        full_url = href if href.startswith("http") else f"https://www.target.com{href}"
        full_url = full_url.split("?", 1)[0]
        m = _TCIN_RE.search(full_url)
        tcin = m.group(1) if m else hashlib.sha1(full_url.encode("utf-8")).hexdigest()[:16]
        if tcin in seen:
            continue

        text = str(card.get("text") or "").strip()
        lower_text = text.lower()
        if any(tok in lower_text for tok in ("out of stock", "sold out", "not sold in stores")):
            continue

        lines = [
            ln.strip()
            for ln in text.splitlines()
            if ln.strip()
            and ln.strip().lower()
            not in (
                "sponsored",
                "add to cart",
                "choose options",
                "shipping",
                "pickup",
                "delivery",
                "highly rated",
                "best seller",
                "top rated",
                "popular pick",
                "new arrival",
            )
            and "bought in last month" not in ln.lower()
        ]
        if not lines:
            continue

        title = ""
        for ln in lines:
            if ln.startswith("$") or ln.lower().startswith(("reg ", "save ", "when purchased", "see low price", "only ", "get it by")):
                continue
            if len(ln) >= 8:
                title = ln
                break
        if not title:
            slug = full_url.split("/p/", 1)[1].split("/-/")[0].replace("-", " ").strip().title()
            title = slug or lines[0]

        price_usd: Optional[float] = None
        for ln in lines:
            ll = ln.lower()
            if ll.startswith(("reg ", "save ", "was ", "free shipping")):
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

        seen.add(tcin)
        listings.append(
            RawListing(
                provider="target_browser",
                external_id=tcin,
                url=full_url,
                title=title[:220],
                price_usd=price_usd,
                shipping_usd=0.0,
                condition="new",
                description=text[:400],
                location_text="Target",
                image_url=str(card.get("img") or ""),
                market_type="retail",
                is_verified=True,
            )
        )
    return listings


async def extract_target_listings_via_ocr(
    png_bytes: bytes,
    search_url: str,
    query: str,
    settings: Settings,
) -> List[RawListing]:
    """Use multimodal vision/OCR to extract visible Target product titles & prices from a screenshot."""
    sys_prompt = (
        "You read e-commerce search screenshots accurately. Return ONLY JSON: "
        '{"items": [{"title": "...", "price_usd": 170.99, "in_stock": true}]}. '
        "Only include products clearly visible with an explicit dollar price."
    )
    res = await chat_vision_json(
        sys_prompt,
        f"Extract visible Target product listings matching '{query}' with their current prices.",
        png_bytes,
        settings,
    )
    items = (res or {}).get("items") or []
    out: List[RawListing] = []
    for idx, row in enumerate(items[:10]):
        if not isinstance(row, dict) or row.get("in_stock") is False:
            continue
        title = str(row.get("title") or "").strip()
        try:
            price = float(row.get("price_usd") or 0.0)
        except (TypeError, ValueError):
            continue
        if not title or price <= 1.0:
            continue
        ext_id = hashlib.sha1(f"{title}:{price}:{idx}".encode("utf-8")).hexdigest()[:16]
        out.append(
            RawListing(
                provider="target_browser",
                external_id=f"ocr-{ext_id}",
                url=search_url,
                title=title[:220],
                price_usd=round(price, 2),
                shipping_usd=0.0,
                condition="new",
                description=f"Extracted via Target browser OCR for '{query}'",
                location_text="Target",
                market_type="retail",
                is_verified=True,
            )
        )
    return out


@register_provider
class TargetBrowserProvider(BaseProvider):
    """Target product/price search via chromium-webtop CDP with screenshot OCR fallback."""

    capabilities = ProviderCapabilities(
        name="target_browser",
        display_name="Target (Browser + OCR)",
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
            getattr(settings, "enable_target_browser", True)
            and settings.chromium_cdp_url.strip()
            and is_browser_available()
        )

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        if not self.is_configured(settings):
            return ProviderResult(error="target_browser disabled or CDP unavailable")
        pace_err = await wait_or_check_browser_domain("target.com")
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
                        else await browser.new_context(viewport={"width": 1366, "height": 900})
                    )
                    for q in queries:
                        calls += 1
                        page = await ctx.new_page()
                        try:
                            url = f"https://www.target.com/s?searchTerm={quote_plus(q)}"
                            await page.goto(url, wait_until="load", timeout=30000)
                            await asyncio.sleep(random.uniform(5.5, 7.0))
                            await page.mouse.wheel(0, 600)
                            await asyncio.sleep(3.5)
                            title = await page.title()
                            body = await page.inner_text("body")
                            if _is_blocked_page(title, body):
                                record_browser_domain_challenge("target.com")
                                return ProviderResult(
                                    listings=all_listings,
                                    api_calls=calls,
                                    error="Target served robot/human challenge",
                                )
                            cards = await page.evaluate(_EXTRACT_TARGET_JS)
                            parsed = parse_target_cards(cards or [])
                            if not parsed and len(body) > 1000:
                                png = await page.screenshot(type="png", full_page=False)
                                parsed = await extract_target_listings_via_ocr(png, url, q, settings)
                            for lst in parsed:
                                if lst.external_id not in seen_ids:
                                    seen_ids.add(lst.external_id)
                                    all_listings.append(lst)
                            record_browser_domain_success("target.com")
                        finally:
                            try:
                                await asyncio.wait_for(page.close(), timeout=8.0)
                            except Exception:
                                pass
            except Exception as exc:
                logger.warning("target_browser error for %s: %s", watch_item.name, exc)
                return ProviderResult(listings=all_listings, api_calls=calls, error=str(exc))

        return ProviderResult(listings=all_listings, api_calls=calls)

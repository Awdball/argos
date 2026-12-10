"""Direct product-page in-stock monitor provider (BigCommerce, Shopify, JSON-LD, Microdata, generic)."""

from dataclasses import dataclass
import asyncio
import hashlib
import html as html_lib
import json
import logging
import re
from typing import Any, Optional
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
import httpx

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
from argos.providers.registry import register_provider

logger = logging.getLogger(__name__)

_BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

_OOS_TOKENS = (
    "out of stock",
    "sold out",
    "currently unavailable",
    "temporarily out of stock",
    "no longer available",
    "notify me when available",
    "discontinued",
)


@dataclass
class StockPageStatus:
    """Parsed availability and metadata from a direct product page."""

    in_stock: Optional[bool]
    reason: str
    title: str = ""
    price_usd: Optional[float] = None
    image_url: str = ""


def _safe_price(val: Any) -> Optional[float]:
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)):
        v = float(val)
        return round(v, 2) if 0.5 < v < 500000.0 else None
    cleaned = re.sub(r"[^\d.]", "", str(val))
    if not cleaned:
        return None
    try:
        v = float(cleaned)
        return round(v, 2) if 0.5 < v < 500000.0 else None
    except ValueError:
        return None


def _abs_url(raw: str, base_url: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if val.startswith("//"):
        return f"https:{val}"
    if val.startswith("/") and base_url:
        return urljoin(base_url, val)
    return val


def _extract_bc_data(raw_html: str) -> Optional[dict]:
    m = re.search(r"var\s+BCData\s*=\s*(\{.*?\})\s*;", raw_html, re.S)
    if not m:
        return None
    try:
        parsed = json.loads(m.group(1))
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _walk_jsonld_products(obj: Any) -> list[dict]:
    found: list[dict] = []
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
    return found


def _extract_title(soup: BeautifulSoup) -> str:
    for sel in (".productView-title", "h1.product_title", "h1"):
        node = soup.select_one(sel)
        if node:
            txt = html_lib.unescape(node.get_text(" ", strip=True))
            if 3 <= len(txt) <= 180:
                return txt
    for attr_name, attr_val in (("property", "og:title"), ("name", "twitter:title")):
        meta = soup.find("meta", attrs={attr_name: attr_val})
        if meta and meta.get("content"):
            txt = html_lib.unescape(str(meta["content"]).strip())
            if txt:
                return txt[:180]
    if soup.title:
        return html_lib.unescape(soup.title.get_text(" ", strip=True))[:180]
    return ""


def _extract_image(soup: BeautifulSoup, base_url: str) -> str:
    meta_img = soup.find("meta", attrs={"itemprop": "image"})
    if meta_img and meta_img.get("content"):
        return _abs_url(str(meta_img["content"]), base_url)
    for attr_name, attr_val in (("property", "og:image"), ("name", "twitter:image")):
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            return _abs_url(str(tag["content"]), base_url)
    return ""


def parse_stock_page(raw_html: str, url: str = "") -> StockPageStatus:
    """Parse stock availability, title, price, and image from a product page."""
    try:
        soup = BeautifulSoup(raw_html, "lxml")
    except Exception:
        soup = BeautifulSoup(raw_html, "html.parser")

    title = _extract_title(soup)
    image_url = _extract_image(soup, url)
    price_usd: Optional[float] = None

    # 1. BigCommerce BCData
    bc = _extract_bc_data(raw_html)
    if bc and isinstance(bc.get("product_attributes"), dict):
        attrs = bc["product_attributes"]
        p_info = attrs.get("price") or {}
        if isinstance(p_info, dict):
            wt = p_info.get("without_tax") or p_info.get("with_tax") or {}
            if isinstance(wt, dict):
                price_usd = _safe_price(wt.get("value"))
        if isinstance(attrs.get("instock"), bool):
            instock = attrs["instock"]
            if instock:
                return StockPageStatus(
                    in_stock=True,
                    reason="BigCommerce BCData instock=true",
                    title=title,
                    price_usd=price_usd,
                    image_url=image_url,
                )
            msg = str(attrs.get("out_of_stock_message") or attrs.get("purchasing_message") or "out of stock").strip()
            return StockPageStatus(
                in_stock=False,
                reason=f"BigCommerce BCData instock=false ({msg})",
                title=title,
                price_usd=price_usd,
                image_url=image_url,
            )

    # 2. JSON-LD Product offers
    ld_availabilities: list[str] = []
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        raw_json = script.string or script.get_text() or ""
        if not raw_json.strip():
            continue
        try:
            parsed = json.loads(raw_json)
        except json.JSONDecodeError:
            continue
        for prod in _walk_jsonld_products(parsed):
            if not title and prod.get("name"):
                title = html_lib.unescape(str(prod["name"]).strip())[:180]
            if not image_url and prod.get("image"):
                pimg = prod["image"]
                if isinstance(pimg, list):
                    pimg = pimg[0] if pimg else ""
                elif isinstance(pimg, dict):
                    pimg = pimg.get("url", "")
                image_url = _abs_url(str(pimg or ""), url)
            offers = prod.get("offers")
            offer_list = offers if isinstance(offers, list) else ([offers] if isinstance(offers, dict) else [])
            for off in offer_list:
                if not isinstance(off, dict):
                    continue
                if price_usd is None:
                    price_usd = _safe_price(off.get("price") or off.get("lowPrice"))
                avail = str(off.get("availability") or "").lower()
                if avail:
                    ld_availabilities.append(avail)

    # Extract meta price if still absent
    if price_usd is None:
        for attr_name, attr_val in (
            ("itemprop", "price"),
            ("property", "product:price:amount"),
            ("property", "og:price:amount"),
        ):
            tag = soup.find("meta", attrs={attr_name: attr_val})
            if tag and tag.get("content"):
                price_usd = _safe_price(tag["content"])
                if price_usd is not None:
                    break

    if ld_availabilities:
        if any(tok in a for a in ld_availabilities for tok in ("instock", "limitedavailability", "onlineonly")):
            return StockPageStatus(True, "JSON-LD Product availability=InStock", title, price_usd, image_url)
        if all(any(tok in a for tok in ("outofstock", "soldout", "discontinued")) for a in ld_availabilities):
            return StockPageStatus(False, "JSON-LD Product availability=OutOfStock", title, price_usd, image_url)

    # 3. Meta product:availability / og:availability
    for attr_name, attr_val in (("property", "product:availability"), ("property", "og:availability")):
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            val = str(tag["content"]).strip().lower()
            if any(tok in val for tok in ("instock", "in stock", "available")) and "out" not in val and "unavail" not in val:
                return StockPageStatus(True, f"Meta {attr_val}={val}", title, price_usd, image_url)
            if any(tok in val for tok in ("out of stock", "oos", "outofstock", "soldout", "unavailable")):
                return StockPageStatus(False, f"Meta {attr_val}={val}", title, price_usd, image_url)

    # 4. Main product Microdata itemprop="availability" (scoped away from related-product carousels)
    scope = (
        soup.select_one(".productView")
        or soup.select_one("[itemtype*='schema.org/Product']")
        or soup.select_one("main")
        or soup
    )
    avail_tags = scope.find_all(attrs={"itemprop": "availability"})
    micro_vals: list[str] = []
    for tag in avail_tags:
        if tag.find_parent(class_=re.compile(r"(carousel|related|upsell|cross-sell)", re.I)):
            continue
        raw_avail = str(tag.get("content") or tag.get("href") or tag.get_text(" ", strip=True) or "").lower()
        if raw_avail:
            micro_vals.append(raw_avail)
    if micro_vals:
        if any(tok in a for a in micro_vals for tok in ("instock", "limitedavailability", "onlineonly")):
            return StockPageStatus(True, "Microdata itemprop=availability InStock", title, price_usd, image_url)
        if all(any(tok in a for tok in ("outofstock", "soldout", "discontinued")) for a in micro_vals):
            return StockPageStatus(False, "Microdata itemprop=availability OutOfStock", title, price_usd, image_url)

    # 5. Main product form / WooCommerce / generic Add-to-Cart fallback (strictly scoped)
    product_box = (
        soup.select_one("form[data-cart-item-add]")
        or soup.select_one(".productView")
        or soup.select_one("form.cart")
        or soup.select_one(".summary.entry-summary")
        or soup.select_one(".product-essential")
        or soup.select_one("main")
    )
    if product_box is not None:
        # Clone or filter text excluding related carousels
        box_copy = BeautifulSoup(str(product_box), "html.parser")
        for junk in box_copy.select(".productCarousel, .related-products, [class*='related'], [class*='upsell']"):
            junk.decompose()

        woo_oos = box_copy.select_one(".stock.out-of-stock")
        if woo_oos:
            return StockPageStatus(False, f"WooCommerce stock: {woo_oos.get_text(' ', strip=True)}", title, price_usd, image_url)
        woo_in = box_copy.select_one(".stock.in-stock")
        if woo_in:
            return StockPageStatus(True, f"WooCommerce stock: {woo_in.get_text(' ', strip=True)}", title, price_usd, image_url)

        box_text = box_copy.get_text(" ", strip=True).lower()
        for tok in _OOS_TOKENS:
            if tok != "discontinued" and tok in box_text:
                return StockPageStatus(False, f"Product block contains '{tok}'", title, price_usd, image_url)

        for btn in box_copy.find_all(["button", "input"]):
            btext = (btn.get("value") or btn.get_text(" ", strip=True) or "").strip().lower()
            if any(act in btext for act in ("add to cart", "add to bag", "buy now")):
                if btn.has_attr("disabled") or btn.get("aria-disabled") == "true":
                    if "target.com" in urlparse(url or "").netloc.lower() and price_usd is None:
                        return StockPageStatus(
                            None,
                            "Target shell disabled placeholder (Redsky inventory/pricing withheld by WAF)",
                            title,
                            price_usd,
                            image_url,
                        )
                    return StockPageStatus(False, "Add-to-cart button disabled", title, price_usd, image_url)
                return StockPageStatus(True, f"Active '{btext}' button in main product block", title, price_usd, image_url)

        if "discontinued" in box_text:
            return StockPageStatus(False, "Product block contains 'discontinued'", title, price_usd, image_url)

    return StockPageStatus(None, "availability_indeterminate", title, price_usd, image_url)


async def _fetch_stock_page_chromium(target: str, cdp_url: str = "") -> tuple[Optional[int], str]:
    """Render a client-side SPA product URL in stealth Chromium (or webtop CDP) and return (status, html)."""
    if not is_browser_available():
        return None, ""
    async_pw, using_patchright = get_async_playwright()
    async with BROWSER_LOCK, async_pw() as p:
        async with stealth_browser_session(p, cdp_url=cdp_url) as (browser, _is_remote):
            ctx = await browser.new_context(
                viewport={"width": 1440, "height": 900},
                timezone_id="America/Chicago",
                locale="en-US",
            )
            try:
                if not using_patchright:
                    await ctx.add_init_script(
                        "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
                    )
                page = await ctx.new_page()
                resp = await page.goto(target, wait_until="domcontentloaded", timeout=20000)
                status = resp.status if resp else None
                if status in (404, 410):
                    return status, ""
                try:
                    await page.wait_for_load_state("networkidle", timeout=4500)
                except Exception:
                    await asyncio.sleep(2.5)
                html_body = await page.content()
                return status, html_body or ""
            finally:
                await ctx.close()


async def fetch_stock_page(url: str, settings: Settings) -> tuple[Optional[StockPageStatus], Optional[str]]:
    """Fetch and parse a direct product URL, falling back to curl_cffi and Chromium on JS-rendered SPAs."""
    target = (url or "").strip()
    if not target:
        return None, "missing_watch_url"

    html_body = ""
    last_err = ""
    best_parsed: Optional[StockPageStatus] = None
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True, headers=_BROWSER_HEADERS) as client:
            resp = await client.get(target)
            if resp.status_code in (404, 410):
                return None, f"HTTP {resp.status_code}"
            if resp.status_code == 200:
                html_body = resp.text
            else:
                last_err = f"HTTP {resp.status_code}"
    except Exception as exc:
        last_err = str(exc)

    if not html_body:
        cffi = await fetch_html_curl_cffi(target, timeout=15.0)
        if cffi and cffi[0] in (404, 410):
            return None, f"HTTP {cffi[0]} (curl_cffi)"
        if cffi and cffi[0] == 200 and cffi[1]:
            html_body = cffi[1]
            last_err = ""
        elif cffi:
            last_err = f"HTTP {cffi[0]} (curl_cffi)"

    if html_body:
        best_parsed = parse_stock_page(html_body, target)
        if best_parsed.in_stock is not None:
            return best_parsed, None

    # Fallback: client-side SPA hydration (static HTML had no stock indicator, or HTTP was blocked)
    if is_browser_available():
        try:
            br_status, br_html = await (
                _fetch_stock_page_chromium(target, cdp_url=settings.chromium_cdp_url)
                if settings.chromium_cdp_url.strip()
                else _fetch_stock_page_chromium(target)
            )
            if br_status in (404, 410):
                return None, f"HTTP {br_status} (chromium)"
            if br_html:
                br_parsed = parse_stock_page(br_html, target)
                if br_parsed.in_stock is not None:
                    return br_parsed, None
                if best_parsed is None or (br_parsed.price_usd and not best_parsed.price_usd):
                    best_parsed = br_parsed
        except Exception as exc:
            logger.debug("Stock page Chromium fallback failed for %s: %s", target, exc)
            if not last_err:
                last_err = str(exc)

    if best_parsed is not None:
        if best_parsed.in_stock is None:
            return best_parsed, f"indeterminate:{best_parsed.reason}"
        return best_parsed, None

    return None, last_err or "fetch_failed"


@register_provider
class StockPageProvider(BaseProvider):
    """Monitors a specific product URL (`watch_url`) for out-of-stock -> in-stock transitions."""

    capabilities = ProviderCapabilities(
        name="stock_page",
        display_name="Direct In-Stock Monitor",
        market_type="retail",
        supports_geo=False,
        supports_shipping=False,
        requires_api_key=False,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=15,
        hot_interval_minutes=5,
    )

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        url = (getattr(watch_item, "watch_url", "") or "").strip()
        if not url:
            return ProviderResult(listings=[], api_calls=0)

        parsed, err = await fetch_stock_page(url, settings)
        dom = urlparse(url).netloc.lower().removeprefix("www.")
        if err or parsed is None:
            gaps = []
            if dom and err and any(code in err for code in ("403", "429", "503")):
                gaps.append(
                    {
                        "domain": dom,
                        "retailer_name": dom,
                        "recommended_by": "stock_page",
                        "reason": f"Direct stock monitor blocked: {err}",
                        "sample_item": watch_item.name,
                    }
                )
            return ProviderResult(listings=[], gaps=gaps, error=err or "stock_fetch_failed", api_calls=1)

        if parsed.in_stock is False:
            return ProviderResult(listings=[], api_calls=1)

        # Item is IN STOCK!
        price = parsed.price_usd if parsed.price_usd is not None else (watch_item.retail_baseline_usd or 0.0)
        ext_id = hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]
        listing = RawListing(
            provider="stock_page",
            external_id=ext_id,
            url=url,
            title=parsed.title or watch_item.name,
            price_usd=float(price),
            shipping_usd=0.0,
            condition="new",
            description=f"IN STOCK — {parsed.reason}",
            location_text=dom,
            image_url=parsed.image_url,
            market_type="retail",
            is_verified=True,
        )
        return ProviderResult(listings=[listing], api_calls=1)

"""Official eBay Browse API provider (free developer tier; supports landed cost)."""

import base64
import logging
import time
from typing import Dict, Optional, Tuple
from urllib.parse import quote

import httpx

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import BaseProvider, ProviderCapabilities, ProviderResult, RawListing
from argos.providers.registry import register_provider

logger = logging.getLogger(__name__)


@register_provider
class EbayProvider(BaseProvider):
    """Searches eBay Browse API with item price + shipping landed cost."""

    capabilities = ProviderCapabilities(
        name="ebay",
        display_name="eBay Browse API",
        market_type="secondhand",
        supports_geo=False,
        supports_shipping=True,
        requires_api_key=True,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=60,
        hot_interval_minutes=20,
        excluded_categories=("firearms",),
    )

    def __init__(self) -> None:
        self._token: Optional[str] = None
        self._token_expires_at: float = 0.0
        self._warned_sandbox: bool = False

    def is_configured(self, settings: Settings) -> bool:
        return bool(settings.ebay_client_id.strip() and settings.ebay_client_secret.strip())

    def _is_sandbox(self, settings: Settings) -> bool:
        if settings.ebay_sandbox is not None:
            return bool(settings.ebay_sandbox)
        cid = settings.ebay_client_id.strip().upper()
        csec = settings.ebay_client_secret.strip().upper()
        return "-SBX-" in cid or csec.startswith("SBX-")

    def _base_url(self, settings: Settings) -> str:
        return "https://api.sandbox.ebay.com" if self._is_sandbox(settings) else "https://api.ebay.com"

    async def _get_token(self, client: httpx.AsyncClient, settings: Settings) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token
        creds = f"{settings.ebay_client_id}:{settings.ebay_client_secret}".encode("utf-8")
        auth = base64.b64encode(creds).decode("ascii")
        resp = await client.post(
            f"{self._base_url(settings)}/identity/v1/oauth2/token",
            headers={
                "Authorization": f"Basic {auth}",
                "Content-Type": "application/x-www-form-urlencoded",
            },
            data={
                "grant_type": "client_credentials",
                "scope": "https://api.ebay.com/oauth/api_scope",
            },
        )
        resp.raise_for_status()
        payload = resp.json()
        self._token = payload["access_token"]
        self._token_expires_at = now + int(payload.get("expires_in", 7200))
        return self._token

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        if not self.is_configured(settings):
            return ProviderResult(listings=[], api_calls=0)
        if self._is_sandbox(settings) and not self._warned_sandbox:
            self._warned_sandbox = True
            logger.warning(
                "eBay provider is configured with SANDBOX credentials (-SBX-); "
                "live eBay secondhand listings require Production EBAY_CLIENT_ID / EBAY_CLIENT_SECRET."
            )

        queries = (watch_item.search_queries or [watch_item.name])[:3]
        seen: Dict[str, RawListing] = {}
        calls = 0
        na_only = bool(getattr(watch_item, "north_america_only", True))
        headers_base = {
            "X-EBAY-C-MARKETPLACE-ID": "EBAY_US",
            # Ask eBay to quote CALCULATED shipping to the home ZIP instead of omitting it.
            "X-EBAY-C-ENDUSERCTX": f"contextualLocation=country%3DUS%2Czip%3D{quote(settings.home_postal or '')}",
        }
        filters = ["buyingOptions:{FIXED_PRICE|AUCTION}"]
        if na_only:
            filters.append("itemLocationRegion:NORTH_AMERICA")
        price_ceiling = _price_ceiling(watch_item)
        detail_lookups = 0

        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                token = await self._get_token(client, settings)
            except Exception as exc:
                return ProviderResult(listings=[], error=f"eBay OAuth failed: {exc}", api_calls=1)
            headers = {"Authorization": f"Bearer {token}", **headers_base}

            for q in queries:
                calls += 1
                try:
                    resp = await client.get(
                        f"{self._base_url(settings)}/buy/browse/v1/item_summary/search",
                        headers=headers,
                        params={
                            "q": q,
                            "limit": 25,
                            "sort": "newlyListed",
                            "filter": ",".join(filters),
                        },
                    )
                    resp.raise_for_status()
                    data = resp.json()
                except Exception as exc:
                    logger.warning("eBay search %r failed: %s", q, exc)
                    continue

                for item in data.get("itemSummaries", []):
                    ext_id = str(item.get("itemId") or "")
                    if not ext_id or ext_id in seen:
                        continue
                    price_obj = item.get("price") or {}
                    try:
                        price = float(price_obj["value"])
                    except (KeyError, TypeError, ValueError):
                        continue

                    loc = item.get("itemLocation") or {}
                    country = str(loc.get("country") or "").strip().upper()
                    # Belt-and-braces: region filter is server-side, but drop strays client-side too.
                    if na_only and country and country not in NORTH_AMERICA_COUNTRIES:
                        continue

                    shipping, shipping_known, ship_note = parse_shipping(item)
                    if (
                        not shipping_known
                        and detail_lookups < _MAX_DETAIL_LOOKUPS
                        and (price_ceiling is None or price <= price_ceiling)
                    ):
                        detail_lookups += 1
                        calls += 1
                        try:
                            d = await client.get(
                                f"{self._base_url(settings)}/buy/browse/v1/item/{quote(ext_id, safe='')}",
                                headers=headers,
                            )
                            if d.status_code == 200:
                                shipping, shipping_known, ship_note = parse_shipping(d.json())
                        except Exception as exc:
                            logger.debug("eBay getItem shipping lookup failed for %s: %s", ext_id, exc)

                    loc_text = ", ".join(
                        p for p in [loc.get("city"), loc.get("stateOrProvince"), loc.get("country")] if p
                    )
                    cond = (item.get("condition") or "used").lower()
                    market_type = "new" if "new" in cond and "open" not in cond else "secondhand"
                    img = (item.get("thumbnailImages") or [{}])[0].get("imageUrl") or (
                        (item.get("image") or {}).get("imageUrl") or ""
                    )
                    desc = item.get("shortDescription") or ""
                    if ship_note:
                        desc = f"{ship_note}. {desc}".strip()

                    seen[ext_id] = RawListing(
                        provider="ebay",
                        external_id=ext_id,
                        url=item.get("itemWebUrl") or "",
                        title=item.get("title") or "",
                        price_usd=price,
                        shipping_usd=shipping,
                        condition=cond,
                        description=desc,
                        location_text=loc_text,
                        image_url=img,
                        market_type=market_type,
                        shipping_known=shipping_known,
                        country=country,
                    )

        return ProviderResult(listings=list(seen.values()), api_calls=calls)


NORTH_AMERICA_COUNTRIES = frozenset({"US", "CA", "MX"})
_MAX_DETAIL_LOOKUPS = 6


def _price_ceiling(watch_item: WatchItem) -> Optional[float]:
    """Highest target that could still make a listing a deal (skip shipping lookups above it)."""
    vals = [
        v
        for v in (
            getattr(watch_item, "used_deal_target_usd", None),
            getattr(watch_item, "new_deal_target_usd", None),
        )
        if v
    ]
    if vals:
        return float(max(vals))
    base = getattr(watch_item, "retail_baseline_usd", None)
    return float(base) if base else None


def parse_shipping(item: dict) -> Tuple[float, bool, str]:
    """Return (cheapest_shipping_usd, shipping_known, note) from an eBay item/summary payload."""
    opts = item.get("shippingOptions") or []
    costs: list[float] = []
    for opt in opts:
        if not isinstance(opt, dict):
            continue
        val = (opt.get("shippingCost") or {}).get("value")
        if val is None:
            continue
        try:
            costs.append(float(val))
        except (TypeError, ValueError):
            continue
    if costs:
        cheapest = round(min(costs), 2)
        return cheapest, True, ("Free shipping" if cheapest == 0 else f"Shipping ${cheapest:.2f}")
    pickup = item.get("pickupOptions") or []
    if not opts and pickup:
        return 0.0, True, "Local pickup only"
    return 0.0, False, "Shipping cost not quoted"

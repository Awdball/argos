"""Sanitized public wishlist snapshot builder and Cloudflare Worker KV sync."""

import logging
from typing import Any, Dict, List, Optional, Set

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from argos.companion import (
    _HARD_REJECT_PREFIXES,
    _RETAIL_PROVIDERS,
    _SECONDHAND_PROVIDERS,
    _is_listing_suppressed,
    _is_valid_benchmark_price,
)
from argos.config import Settings
from argos.db import get_session
from argos.models import User, WatchItem, utcnow

logger = logging.getLogger(__name__)


def _best_retail_for_public(item: WatchItem) -> Optional[Dict[str, Any]]:
    """Extract only matched, non-rejected retail buy links (never local/junk listings)."""
    now_dt = utcnow()
    listings = list(item.listings or [])
    expired_urls = {
        (lst.url or "").strip()
        for lst in listings
        if lst.state == "quiesced_expired" and (lst.url or "").strip()
    }
    retail_listings = [
        lst
        for lst in listings
        if lst.provider not in _SECONDHAND_PROVIDERS
        and lst.provider != "reddit_classifieds"
        and (lst.provider in _RETAIL_PROVIDERS or lst.condition == "new")
        and lst.state != "out_of_stock"
        and not _is_listing_suppressed(lst, now_dt)
        and not (lst.deal_reason or "").startswith(_HARD_REJECT_PREFIXES)
        and (lst.url or "").startswith(("https://", "http://"))
        and lst.landed_cost_usd > 0
    ]
    if retail_listings:
        best = min(retail_listings, key=lambda l: l.landed_cost_usd)
        return {
            "price_usd": round(float(best.landed_cost_usd), 2),
            "retailer_name": best.location_text or best.provider,
            "buy_url": best.url,
        }

    retail_bms = [
        b
        for b in (item.benchmarks or [])
        if b.market_type == "new"
        and _is_valid_benchmark_price(b.price_usd, item.retail_baseline_usd)
        and (b.url or "").strip() not in expired_urls
        and (b.url or "").startswith(("https://", "http://"))
    ]
    if retail_bms:
        best_bm = min(retail_bms, key=lambda b: b.price_usd)
        return {
            "price_usd": round(float(best_bm.price_usd), 2),
            "retailer_name": best_bm.source,
            "buy_url": best_bm.url,
        }

    if (getattr(item, "watch_url", "") or "").startswith(("https://", "http://")):
        return {
            "price_usd": round(float(item.new_deal_target_usd), 2) if item.new_deal_target_usd else None,
            "retailer_name": "",
            "buy_url": item.watch_url,
        }
    return None


def build_public_wishlist_snapshot(session: Session, user: User) -> Dict[str, Any]:
    """Assemble a strictly sanitized public wishlist snapshot containing zero PII/geo."""
    stmt = (
        select(WatchItem)
        .where(
            WatchItem.user_id == user.id,
            WatchItem.is_wishlisted.is_(True),
            WatchItem.status != "archived",
            WatchItem.wishlist_visibility == "all_users",
        )
        .options(
            selectinload(WatchItem.benchmarks),
            selectinload(WatchItem.listings),
            selectinload(WatchItem.claim),
        )
        .order_by(WatchItem.updated_at.desc(), WatchItem.id.desc())
    )
    rows = session.scalars(stmt).all()
    items_out: List[Dict[str, Any]] = []
    for item in rows:
        retail = _best_retail_for_public(item)
        img_url = (item.image_url or "").strip()
        if not img_url.startswith("https://"):
            img_url = ""
        items_out.append(
            {
                "id": item.id,
                "name": item.name,
                "category": item.category,
                "wishlist_notes": item.wishlist_notes or "",
                "retail_baseline_usd": item.retail_baseline_usd,
                "target_price_usd": item.new_deal_target_usd,
                "current_price_usd": retail["price_usd"] if retail else None,
                "retailer_name": retail["retailer_name"] if retail else "",
                "buy_url": retail["buy_url"] if retail else "",
                "image_url": img_url,
                "claimed": bool(item.claim is not None),
            }
        )

    return {
        "share_token": getattr(user, "public_wishlist_token", "") or "",
        "owner_name": (user.display_name or user.username).strip(),
        "allow_claim": bool(getattr(user, "public_wishlist_allow_claim", True)),
        "updated_at": utcnow().isoformat(),
        "items": items_out,
    }


def _worker_cfg(settings: Settings) -> Optional[tuple[str, str]]:
    url = (settings.cf_wishlist_worker_url or "").strip().rstrip("/")
    sec = (settings.cf_wishlist_push_secret or "").strip()
    if not url or not sec:
        return None
    return url, sec


async def sync_public_wishlist_for_user(user_id: int, settings: Settings) -> bool:
    """Push the user's latest sanitized wishlist snapshot to Cloudflare Workers KV."""
    cfg_pair = _worker_cfg(settings)
    if not cfg_pair:
        return False
    worker_url, secret = cfg_pair
    with get_session() as session:
        user = session.get(User, user_id)
        if not user:
            return False
        token = (getattr(user, "public_wishlist_token", "") or "").strip()
        if not token:
            return False
        payload = build_public_wishlist_snapshot(session, user)

    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.put(
            f"{worker_url}/api/snapshot/{token}",
            headers={"Authorization": f"Bearer {secret}"},
            json=payload,
        )
        resp.raise_for_status()
        return True


async def delete_public_wishlist_snapshot(share_token: str, settings: Settings) -> bool:
    """Delete a revoked/disabled wishlist snapshot from Cloudflare Workers KV."""
    cfg_pair = _worker_cfg(settings)
    token = (share_token or "").strip()
    if not cfg_pair or not token:
        return False
    worker_url, secret = cfg_pair
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.delete(
            f"{worker_url}/api/snapshot/{token}",
            headers={"Authorization": f"Bearer {secret}"},
        )
        resp.raise_for_status()
        return True


async def fetch_edge_claims(share_token: str, settings: Settings) -> Set[int]:
    """Fetch item IDs claimed anonymously on the Cloudflare Worker for non-owner viewers."""
    cfg_pair = _worker_cfg(settings)
    token = (share_token or "").strip()
    if not cfg_pair or not token:
        return set()
    worker_url, secret = cfg_pair
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            resp = await client.get(
                f"{worker_url}/api/claims/{token}",
                headers={"Authorization": f"Bearer {secret}"},
            )
            if resp.status_code != 200:
                return set()
            ids = resp.json().get("claimed_item_ids") or []
            return {int(x) for x in ids}
    except Exception:
        return set()


async def sync_all_public_wishlists(settings: Settings) -> int:
    """Refresh all enabled public wishlist snapshots (used periodically by scheduler)."""
    if not _worker_cfg(settings):
        return 0
    with get_session() as session:
        user_ids = [
            u.id
            for u in session.scalars(select(User).where(User.public_wishlist_token != "")).all()
            if (u.public_wishlist_token or "").strip()
        ]
    synced = 0
    for uid in user_ids:
        try:
            if await sync_public_wishlist_for_user(uid, settings):
                synced += 1
        except Exception as exc:
            logger.warning("Periodic public wishlist sync failed for user %s: %s", uid, exc)
    return synced

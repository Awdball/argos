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
from argos.models import GiftList, User, WatchItem, WatchItemGiftList, utcnow
import re
from urllib.parse import urlparse
from argos.providers.link_resolver import domain_of, is_non_retail_source_url
from argos.scoring import _contains_term, _matches_required_tokens, matches_variant_specs

logger = logging.getLogger(__name__)


_FRIENDLY_DOMAIN_OVERRIDES = {
    "fidelity.com": "Fidelity",
    "ugift529.com": "Ugift 529",
    "vanguard.com": "Vanguard",
    "schwab.com": "Charles Schwab",
    "target.com": "Target",
    "walmart.com": "Walmart",
    "amazon.com": "Amazon",
    "bestbuy.com": "Best Buy",
    "lego.com": "LEGO",
    "loaded.com": "Loaded",
}
_STRIP_SUBDOMAINS = frozenset({"www", "go", "shop", "store", "app", "m", "my", "donate", "gift", "secure"})


def _friendly_retailer_name(url: str, raw_name: str, tr_map: Dict[str, str]) -> str:
    dom = domain_of(url)
    if dom and dom in tr_map:
        return tr_map[dom]
    clean = (raw_name or "").strip()
    if clean and clean.lower() not in ("msrp_induction", "web", "universal_retail", "bestbuy_browser", "costco_browser", "walmart_browser", "target_browser") and not clean.lower().startswith("www."):
        return clean
    if dom:
        parts = [p for p in dom.split(".") if p]
        while len(parts) > 2 and parts[0] in _STRIP_SUBDOMAINS:
            parts.pop(0)
        base_dom = ".".join(parts)
        if base_dom in _FRIENDLY_DOMAIN_OVERRIDES:
            return _FRIENDLY_DOMAIN_OVERRIDES[base_dom]
        stem = parts[0] if parts else dom
        return stem.capitalize() if stem else dom
    return clean or "Retailer"



def _url_passes_variant_guard(item: WatchItem, url: str, title: str = "") -> bool:
    """Verify a scraped benchmark/listing URL doesn't contradict item variant_specs or negative_keywords."""
    slug = re.sub(r"[-_/]+", " ", urlparse(url or "").path).lower()
    hay = f"{title or ''} {slug}".lower().strip()
    if not hay:
        return True
    for neg in item.negative_keywords or []:
        if _contains_term(hay, str(neg)):
            return False
    v_specs = getattr(item, "variant_specs", None)
    if isinstance(v_specs, dict) and v_specs:
        ok, _ = matches_variant_specs(hay, v_specs)
        if not ok:
            return False
    return True


def _retail_options_for_public(item: WatchItem, limit: int = 5) -> List[Dict[str, Any]]:
    """Extract ordered, deduplicated reliable retail buy links (never forums, discussion threads, or junk)."""
    now_dt = utcnow()
    listings = list(item.listings or [])
    expired_urls = {
        (lst.url or "").strip()
        for lst in listings
        if lst.state == "quiesced_expired" and (lst.url or "").strip()
    }
    tr_name_map: Dict[str, str] = {}
    for tr in item.trusted_retailers or []:
        if isinstance(tr, dict):
            dom = str(tr.get("domain") or "").strip().lower().removeprefix("www.")
            if dom and tr.get("name") and not is_non_retail_source_url(dom):
                tr_name_map[dom] = str(tr["name"]).strip()

    by_domain: Dict[str, Dict[str, Any]] = {}

    # 0. User-pinned canonical product URL (highest priority, overrides same-domain scraped links)
    pinned_url = (getattr(item, "pinned_url", "") or "").strip()
    if pinned_url.startswith(("https://", "http://")) and not is_non_retail_source_url(pinned_url):
        pdom = domain_of(pinned_url) or "pinned"
        by_domain[pdom] = {
            "domain": pdom,
            "name": _friendly_retailer_name(pinned_url, "", tr_name_map),
            "price_usd": round(float(item.retail_baseline_usd), 2) if item.retail_baseline_usd else None,
            "url": pinned_url,
            "kind": "pinned",
        }

    # 1. Live matched retail listings (highest priority, real prices)
    retail_listings = [
        lst
        for lst in listings
        if lst.provider not in _SECONDHAND_PROVIDERS
        and lst.provider != "reddit_classifieds"
        and (lst.provider in _RETAIL_PROVIDERS or lst.condition == "new")
        and lst.state != "out_of_stock"
        and (not _is_listing_suppressed(lst, now_dt) or lst.state == "quiesced_outcompeted")
        and not (lst.deal_reason or "").startswith(_HARD_REJECT_PREFIXES)
        and (lst.url or "").startswith(("https://", "http://"))
        and not is_non_retail_source_url(lst.url or "")
        and lst.landed_cost_usd > 0
    ]
    for lst in sorted(retail_listings, key=lambda l: l.landed_cost_usd):
        dom = domain_of(lst.url) or lst.provider
        if not dom or dom in by_domain or is_non_retail_source_url(dom):
            continue
        by_domain[dom] = {
            "domain": dom,
            "name": _friendly_retailer_name(lst.url, lst.location_text or lst.provider, tr_name_map),
            "price_usd": round(float(lst.landed_cost_usd), 2),
            "url": lst.url,
            "kind": "listing",
        }

    # 2. Verified retail benchmarks (e.g. MSRP product page or retail hit — never forums/threads)
    retail_bms = [
        b
        for b in (item.benchmarks or [])
        if b.market_type == "new"
        and _is_valid_benchmark_price(b.price_usd, item.retail_baseline_usd)
        and (b.url or "").strip() not in expired_urls
        and (b.url or "").startswith(("https://", "http://"))
        and not is_non_retail_source_url(b.url or "")
        and _url_passes_variant_guard(item, b.url or "", getattr(b, "title", "") or "")
    ]
    for bm in sorted(retail_bms, key=lambda b: b.price_usd):
        dom = domain_of(bm.url)
        if not dom or dom in by_domain or is_non_retail_source_url(dom):
            continue
        by_domain[dom] = {
            "domain": dom,
            "name": _friendly_retailer_name(bm.url, bm.source, tr_name_map),
            "price_usd": round(float(bm.price_usd), 2),
            "url": bm.url,
            "kind": "benchmark",
        }

    # 3. Direct watch_url if set and retail-safe
    watch_url = (getattr(item, "watch_url", "") or "").strip()
    if watch_url.startswith(("https://", "http://")) and not is_non_retail_source_url(watch_url):
        dom = domain_of(watch_url)
        if dom and dom not in by_domain:
            by_domain[dom] = {
                "domain": dom,
                "name": _friendly_retailer_name(watch_url, "", tr_name_map),
                "price_usd": round(float(item.retail_baseline_usd), 2) if item.retail_baseline_usd else None,
                "url": watch_url,
                "kind": "watch_url",
            }

    # 4. Vetted trusted retailers from Stage 4 induction (direct product URL or trusted storefront)
    for tr in item.trusted_retailers or []:
        if not isinstance(tr, dict):
            continue
        dom = str(tr.get("domain") or "").strip().lower().removeprefix("www.")
        if not dom or dom in by_domain or is_non_retail_source_url(dom):
            continue
        tr_url = str(tr.get("url") or "").strip()
        if tr_url.startswith(("https://", "http://")) and not is_non_retail_source_url(tr_url):
            if not _url_passes_variant_guard(item, tr_url, str(tr.get("name") or "")):
                continue
            link = tr_url
        else:
            link = f"https://{dom}"
        by_domain[dom] = {
            "domain": dom,
            "name": str(tr.get("name") or "").strip() or _friendly_retailer_name(link, dom, tr_name_map),
            "price_usd": None,
            "url": link,
            "kind": "trusted_retailer",
        }

    options = list(by_domain.values())
    kind_rank = {"pinned": 0, "listing": 1, "benchmark": 2, "watch_url": 3, "trusted_retailer": 4}
    options.sort(
        key=lambda o: (
            kind_rank.get(str(o.get("kind")), 9),
            0 if o.get("price_usd") is not None else 1,
            o["price_usd"] if o.get("price_usd") is not None else 1e9,
        )
    )
    return options[:limit]


def _best_retail_for_public(item: WatchItem) -> Optional[Dict[str, Any]]:
    """Extract top matched retail buy link (preserving backwards-compatible dict shape)."""
    options = _retail_options_for_public(item)
    if not options:
        return None
    top = options[0]
    return {
        "price_usd": top["price_usd"],
        "retailer_name": top["name"],
        "buy_url": top["url"],
    }


def _serialize_public_wishlist_items(
    rows: List[WatchItem],
    recipient_labels: Optional[Dict[int, List[str]]] = None,
    include_recipient_prefix: bool = False,
) -> List[Dict[str, Any]]:
    """Convert WatchItems into sanitized public wishlist items with zero PII/geo."""
    items_out: List[Dict[str, Any]] = []
    for item in rows:
        options = _retail_options_for_public(item)
        top = options[0] if options else None
        img_url = (item.image_url or "").strip()
        if not img_url.startswith("https://"):
            img_url = ""
        labels = (recipient_labels or {}).get(item.id, [])
        notes = (item.wishlist_notes or "").strip()
        items_out.append(
            {
                "id": item.id,
                "name": item.name,
                "category": item.category,
                "watch_mode": getattr(item, "watch_mode", "deal"),
                "wishlist_notes": notes,
                "recipients": labels,
                "pinned_url": (getattr(item, "pinned_url", "") or "").strip(),
                "variant_specs": dict(getattr(item, "variant_specs", None) or {}),
                "retail_baseline_usd": item.retail_baseline_usd,
                "target_price_usd": item.new_deal_target_usd,
                "current_price_usd": top["price_usd"] if top else None,
                "retailer_name": top["name"] if top else "",
                "buy_url": top["url"] if top else "",
                "retailer_options": options,
                "image_url": img_url,
                "claimed": bool(item.claim is not None),
            }
        )
    return items_out


def build_public_wishlist_snapshot(session: Session, user: User) -> Dict[str, Any]:
    """Assemble a strictly sanitized public wishlist snapshot containing zero PII/geo."""
    stmt = (
        select(WatchItem)
        .where(
            WatchItem.user_id == user.id,
            WatchItem.is_wishlisted.is_(True),
            WatchItem.gift_list_id.is_(None),
            ~WatchItem.gift_list_memberships.any(),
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
    return {
        "share_token": getattr(user, "public_wishlist_token", "") or "",
        "owner_name": (user.display_name or user.username).strip(),
        "allow_claim": bool(getattr(user, "public_wishlist_allow_claim", True)),
        "updated_at": utcnow().isoformat(),
        "items": _serialize_public_wishlist_items(rows),
    }


def build_gift_list_snapshot(session: Session, gift_list: GiftList) -> Dict[str, Any]:
    """Assemble a sanitized public snapshot for an individual or unified recipient GiftList."""
    is_unified = bool(getattr(gift_list, "is_unified", False))
    stmt = (
        select(WatchItem)
        .where(WatchItem.status != "archived")
        .options(
            selectinload(WatchItem.benchmarks),
            selectinload(WatchItem.listings),
            selectinload(WatchItem.claim),
            selectinload(WatchItem.gift_list),
            selectinload(WatchItem.gift_list_memberships).selectinload(WatchItemGiftList.gift_list),
        )
        .order_by(WatchItem.updated_at.desc(), WatchItem.id.desc())
    )
    if is_unified:
        owner_list_ids = list(
            session.scalars(
                select(GiftList.id).where(GiftList.owner_user_id == gift_list.owner_user_id)
            ).all()
        )
        stmt = stmt.where(
            WatchItem.gift_list_id.in_(owner_list_ids)
            | WatchItem.gift_list_memberships.any(
                WatchItemGiftList.gift_list_id.in_(owner_list_ids)
            )
        )
    else:
        stmt = stmt.where(
            (WatchItem.gift_list_id == gift_list.id)
            | WatchItem.gift_list_memberships.any(WatchItemGiftList.gift_list_id == gift_list.id)
        )
    rows = session.scalars(stmt).all()
    recipient_labels: Dict[int, List[str]] = {}
    for it in rows:
        names: List[str] = []
        seen_names: set[str] = set()
        for mem in getattr(it, "gift_list_memberships", None) or []:
            gl = getattr(mem, "gift_list", None)
            if gl and not getattr(gl, "is_unified", False):
                rname = (gl.recipient_name or gl.name or "").strip()
                if rname and rname.lower() not in seen_names:
                    seen_names.add(rname.lower())
                    names.append(rname)
        if not names and getattr(it, "gift_list", None) and not getattr(it.gift_list, "is_unified", False):
            rname = (it.gift_list.recipient_name or it.gift_list.name or "").strip()
            if rname:
                names.append(rname)
        recipient_labels[it.id] = names

    display_owner = (gift_list.recipient_name or gift_list.name or "Gift List").strip()
    return {
        "share_token": gift_list.public_token,
        "owner_name": display_owner,
        "allow_claim": bool(gift_list.allow_claim),
        "updated_at": utcnow().isoformat(),
        "items": _serialize_public_wishlist_items(
            rows,
            recipient_labels=recipient_labels,
            include_recipient_prefix=is_unified,
        ),
    }


async def sync_gift_list_snapshot(gift_list_id: int, settings: Settings) -> bool:
    """Push a GiftList's sanitized snapshot to Cloudflare Workers KV."""
    cfg_pair = _worker_cfg(settings)
    if not cfg_pair:
        return False
    worker_url, secret = cfg_pair
    with get_session() as session:
        gl = session.get(GiftList, gift_list_id)
        if not gl or not (gl.public_token or "").strip():
            return False
        token = gl.public_token.strip()
        payload = build_gift_list_snapshot(session, gl)

    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.put(
            f"{worker_url}/api/snapshot/{token}",
            headers={"Authorization": f"Bearer {secret}"},
            json=payload,
        )
        resp.raise_for_status()
        return True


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
        gift_list_ids = [
            gl.id
            for gl in session.scalars(select(GiftList).where(GiftList.public_token != "")).all()
            if (gl.public_token or "").strip()
        ]
    synced = 0
    for uid in user_ids:
        try:
            if await sync_public_wishlist_for_user(uid, settings):
                synced += 1
        except Exception as exc:
            logger.warning("Periodic public wishlist sync failed for user %s: %s", uid, exc)
    for gl_id in gift_list_ids:
        try:
            if await sync_gift_list_snapshot(gl_id, settings):
                synced += 1
        except Exception as exc:
            logger.warning("Periodic gift list sync failed for list %s: %s", gl_id, exc)
    return synced

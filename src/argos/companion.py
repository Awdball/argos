"""Enriched read-model builder for the Argos web companion app."""

from datetime import timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from argos.config import Settings
from argos.auth import (
    can_viewer_see_wishlist_item,
    get_owner_circle_viewer_ids,
    serialize_anonymous_claim_for_viewer,
)
from argos.models import (
    ApiUsageLog,
    GiftList,
    GiftListCollaborator,
    HermesActivity,
    Listing,
    ProviderGap,
    User,
    WatchItem,
    WatchItemGiftList,
    WishlistClaim,
    utcnow,
)
from argos.providers.link_resolver import is_non_retail_source_url
from argos.providers.registry import get_provider, list_providers
from argos.scheduler import effective_interval_minutes
from argos.specs import (
    HARD_REJECT_REASON_PREFIXES as _HARD_REJECT_PREFIXES,
    SUPPRESSED_LISTING_STATES as _SUPPRESSED_STATES,
    compute_listing_viability,
    normalize_structured_spec,
)

_SECONDHAND_PROVIDERS = {"craigslist", "ebay", "facebook_browser"}
_RETAIL_PROVIDERS = {"universal_retail", "woot", "slickdeals", "bestbuy_browser", "costco_browser", "walmart_browser", "target_browser"}


def _is_listing_suppressed(lst: Listing, now_dt=None) -> bool:
    if lst.state in _SUPPRESSED_STATES:
        return True
    if lst.state == "quiesced_timing":
        cur_now = now_dt or utcnow()
        if lst.snooze_until is None or lst.snooze_until > cur_now:
            return True
    return False


def _domain_of(url: str) -> str:
    host = urlparse(url or "").netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def _pct_off(price: Optional[float], baseline: Optional[float]) -> Optional[float]:
    if price is None or not baseline or baseline <= 0:
        return None
    return round(((baseline - price) / baseline) * 100.0, 1)


def _is_valid_benchmark_price(price: float, baseline: Optional[float]) -> bool:
    if price <= 1.0:
        return False
    if baseline and baseline >= 50.0 and price < baseline * 0.25:
        return False
    if baseline and baseline > 0 and price > baseline * 3.0:
        return False
    return True


def build_item_companion_view(
    item: WatchItem,
    gap_map: Dict[str, ProviderGap],
    settings: Settings,
) -> Dict[str, Any]:
    """Assemble visual card + modal telemetry for a single WatchItem."""
    ts = int(item.updated_at.timestamp()) if item.updated_at else 0
    image_endpoint = f"/api/items/{item.id}/image?v={ts}"
    has_image = bool(item.image_data or item.image_url)

    now_dt = utcnow()

    # 1. Retail listings & benchmarks by domain (excluding forum/discussion/non-retail URLs)
    tr_name_by_domain: Dict[str, str] = {}
    tr_url_by_domain: Dict[str, str] = {}
    for tr in item.trusted_retailers or []:
        if not isinstance(tr, dict):
            continue
        td = str(tr.get("domain") or "").strip().lower().removeprefix("www.")
        if not td or is_non_retail_source_url(td):
            continue
        if tr.get("name"):
            tr_name_by_domain[td] = str(tr["name"]).strip()
        tu = str(tr.get("url") or "").strip()
        if tu.startswith(("https://", "http://")) and not is_non_retail_source_url(tu):
            tr_url_by_domain[td] = tu

    def _canonical_domain(raw_dom: str) -> str:
        clean = raw_dom.lower().removeprefix("www.")
        if clean in tr_name_by_domain:
            return clean
        for tdom in tr_name_by_domain:
            if clean.endswith("." + tdom):
                return tdom
        return clean

    retail_by_domain: Dict[str, Dict[str, Any]] = {}
    for lst in item.listings:
        if lst.provider not in _RETAIL_PROVIDERS and lst.condition != "new":
            continue
        is_above_target_ref = lst.state == "ignored" and (lst.deal_reason or "").startswith("above_target")
        if not compute_listing_viability(lst, now_dt) and not is_above_target_ref:
            continue
        if is_non_retail_source_url(lst.url or ""):
            continue
        dom = _canonical_domain(_domain_of(lst.url) or lst.provider)
        if is_non_retail_source_url(dom):
            continue
        cur = retail_by_domain.get(dom)
        if cur is None or lst.landed_cost_usd < cur["price_usd"]:
            retail_by_domain[dom] = {
                "domain": dom,
                "name": tr_name_by_domain.get(dom) or lst.location_text or dom,
                "price_usd": lst.landed_cost_usd,
                "url": lst.url,
                "title": lst.title,
                "listing_id": lst.id,
                "provider": lst.provider,
                "deal_reason": lst.deal_reason or "",
                "is_live": True,
                "last_seen_at": lst.last_seen_at.isoformat() if lst.last_seen_at else None,
            }

    expired_urls = {
        (lst.url or "").strip()
        for lst in item.listings
        if lst.state == "quiesced_expired" and (lst.url or "").strip()
    }

    bench_by_domain: Dict[str, Dict[str, Any]] = {}
    for b in item.benchmarks:
        if b.market_type != "new" or not _is_valid_benchmark_price(b.price_usd, item.retail_baseline_usd):
            continue
        if (b.url or "").strip() in expired_urls:
            continue
        if is_non_retail_source_url(b.url or b.source or ""):
            continue
        dom = _canonical_domain(_domain_of(b.url) or b.source.lower().removeprefix("www."))
        if not dom or is_non_retail_source_url(dom):
            continue
        raw_src = (b.source or "").strip()
        friendly_name = (
            tr_name_by_domain.get(dom)
            or (raw_src if raw_src and raw_src not in ("msrp_induction", "web") else dom)
        )
        cur = bench_by_domain.get(dom)
        if cur is None or b.price_usd < cur["price_usd"]:
            bench_by_domain[dom] = {
                "domain": dom,
                "name": friendly_name,
                "raw_source": raw_src,
                "price_usd": b.price_usd,
                "url": b.url,
                "title": b.title,
                "observed_at": b.observed_at.isoformat() if b.observed_at else None,
                "is_live": False,
            }

    # Merge trusted_retailers + live retail domains + valid benchmark domains
    retailer_matrix: List[Dict[str, Any]] = []
    seen_domains: set[str] = set()

    def _push_retailer(
        dom: str,
        name: str,
        notes: str = "",
        uncommon: bool = False,
    ) -> None:
        clean_dom = dom.lower().removeprefix("www.")
        if not clean_dom or clean_dom in seen_domains or is_non_retail_source_url(clean_dom):
            return
        seen_domains.add(clean_dom)
        live = retail_by_domain.get(clean_dom)
        bench = bench_by_domain.get(clean_dom)
        gap = gap_map.get(clean_dom)

        if live:
            meets = bool(
                item.new_deal_target_usd is not None
                and live["price_usd"] <= item.new_deal_target_usd
            )
            status = "below_target" if meets else "live_price"
            status_label = "Below New Target" if meets else "Live Price"
            price = live["price_usd"]
            url = live["url"]
            title = live["title"]
            is_live = True
            verified_note = (
                "vendor-verified"
                if "[vendor verified]" in (live.get("deal_reason") or "")
                else "direct storefront scan"
            )
            source_detail = f"Live {live['provider']} scan ({verified_note}) from {clean_dom}"
            observed_at = live.get("last_seen_at")
        elif gap and gap.status != "resolved" and any(code in (gap.reason or "") for code in ("403", "429", "503", "anti-bot")):
            status = "blocked"
            status_label = "Anti-Bot Blocked"
            price = bench["price_usd"] if bench else None
            url = bench["url"] if bench else (tr_url_by_domain.get(clean_dom) or f"https://{clean_dom}")
            title = gap.reason
            is_live = False
            source_detail = (
                f"Seeded from {bench['raw_source'] or clean_dom} research reference; live scan hit WAF/anti-bot ({gap.reason[:100]})"
                if bench
                else f"Anti-bot / WAF blocked automated scan: {gap.reason[:120]}"
            )
            observed_at = bench.get("observed_at") if bench else None
        elif gap and gap.status != "resolved":
            status = "unstructured"
            status_label = "Needs Custom Scraper"
            price = bench["price_usd"] if bench else None
            url = bench["url"] if bench else (tr_url_by_domain.get(clean_dom) or f"https://{clean_dom}")
            title = gap.reason
            is_live = False
            source_detail = (
                f"Seeded from {bench['raw_source'] or clean_dom} research reference; live scan failed ({gap.reason[:100]})"
                if bench
                else f"Needs custom scraper: {gap.reason[:120]}"
            )
            observed_at = bench.get("observed_at") if bench else None
        elif bench:
            meets = bool(
                item.new_deal_target_usd is not None
                and bench["price_usd"] <= item.new_deal_target_usd
            )
            status = "benchmark"
            status_label = "Researched Ref"
            price = bench["price_usd"]
            url = bench["url"]
            title = bench["title"]
            is_live = False
            raw_src = bench.get("raw_source") or clean_dom
            src_desc = (
                "initial 4-stage MSRP lookup"
                if raw_src == "msrp_induction"
                else ("manual user purchase/benchmark" if raw_src == "user_purchased" else f"initial search snippet/page ({raw_src})")
            )
            source_detail = f"Seeded from {src_desc} on {clean_dom} (pre-live scan reference)"
            observed_at = bench.get("observed_at")
        else:
            status = "awaiting_scan"
            status_label = "Awaiting Scan"
            price = None
            url = tr_url_by_domain.get(clean_dom) or f"https://{clean_dom}"
            title = ""
            is_live = False
            source_detail = f"Vetted retailer ({clean_dom}) queued for its first automated price scan"
            observed_at = None

        retailer_matrix.append(
            {
                "name": name or clean_dom,
                "domain": clean_dom,
                "price_usd": price,
                "pct_vs_baseline": _pct_off(price, item.retail_baseline_usd),
                "meets_target": bool(
                    price is not None
                    and item.new_deal_target_usd is not None
                    and price <= item.new_deal_target_usd
                ),
                "url": url,
                "title": title,
                "status": status,
                "status_label": status_label,
                "listing_id": live.get("listing_id") if live else None,
                "is_live": is_live,
                "source_detail": source_detail,
                "observed_at": observed_at,
                "notes": notes,
                "uncommon": uncommon,
            }
        )

    for tr in item.trusted_retailers or []:
        if isinstance(tr, dict):
            _push_retailer(
                str(tr.get("domain") or ""),
                str(tr.get("name") or tr.get("domain") or ""),
                notes=str(tr.get("notes") or ""),
                uncommon=bool(tr.get("uncommon", False)),
            )
    for dom, info in retail_by_domain.items():
        _push_retailer(dom, str(info.get("name") or dom))
    for dom, info in bench_by_domain.items():
        _push_retailer(dom, str(info.get("name") or dom))

    _status_rank = {
        "below_target": 0,
        "live_price": 1,
        "benchmark": 2,
        "awaiting_scan": 3,
        "unstructured": 4,
        "blocked": 5,
    }
    retailer_matrix.sort(
        key=lambda r: (
            0 if r["price_usd"] is not None else 1,
            r["price_usd"] if r["price_usd"] is not None else 1e9,
            _status_rank.get(r["status"], 9),
        )
    )

    priced_retail = [r for r in retailer_matrix if r["price_usd"] is not None]
    live_retail = [r for r in priced_retail if r["is_live"]]
    best_retail = live_retail[0] if live_retail else (priced_retail[0] if priced_retail else None)

    # Historical retail best price across valid new benchmarks + non-suppressed retail listings
    historical_candidates: List[Dict[str, Any]] = []
    for b in item.benchmarks:
        if b.market_type != "new" or not _is_valid_benchmark_price(b.price_usd, item.retail_baseline_usd):
            continue
        if (b.url or "").strip() in expired_urls:
            continue
        if is_non_retail_source_url(b.url or b.source or ""):
            continue
        dom = _canonical_domain(_domain_of(b.url) or b.source.lower().removeprefix("www."))
        if not dom or is_non_retail_source_url(dom):
            continue
        raw_src = (b.source or "").strip()
        friendly_name = tr_name_by_domain.get(dom) or (
            raw_src if raw_src and raw_src not in ("msrp_induction", "web") else dom
        )
        historical_candidates.append(
            {
                "price_usd": b.price_usd,
                "domain": dom,
                "name": friendly_name,
                "url": b.url,
                "title": b.title,
                "observed_at": b.observed_at.isoformat() if b.observed_at else None,
                "is_live": False,
            }
        )
    for r in priced_retail:
        historical_candidates.append(
            {
                "price_usd": r["price_usd"],
                "domain": r["domain"],
                "name": r["name"],
                "url": r["url"],
                "title": r["title"],
                "observed_at": None,
                "is_live": r["is_live"],
            }
        )
    historical_best_retail = (
        min(historical_candidates, key=lambda c: c["price_usd"])
        if historical_candidates
        else None
    )

    # 2. Viable 2nd-hand deals
    viable_secondhand: List[Dict[str, Any]] = []
    for lst in item.listings:
        is_secondhand = lst.provider in _SECONDHAND_PROVIDERS or (
            lst.condition != "new" and lst.provider not in _RETAIL_PROVIDERS
        )
        if not is_secondhand:
            continue
        is_above_target_ref = lst.state == "ignored" and (lst.deal_reason or "").startswith("above_target:")
        if not compute_listing_viability(lst, now_dt) and not is_above_target_ref:
            continue

        target = item.used_deal_target_usd or item.retail_baseline_usd
        meets_target = bool(target is not None and lst.landed_cost_usd <= target)
        within_watch_band = bool(
            meets_target
            or (target is not None and lst.landed_cost_usd <= target * 1.25)
            or lst.state in ("new", "notified")
        )
        if not within_watch_band:
            continue

        viable_secondhand.append(
            {
                "id": lst.id,
                "watch_item_id": item.id,
                "watch_item_name": item.name,
                "provider": lst.provider,
                "url": lst.url,
                "title": lst.title,
                "price_usd": lst.price_usd,
                "shipping_usd": lst.shipping_usd,
                "landed_cost_usd": lst.landed_cost_usd,
                "condition": lst.condition,
                "location_text": lst.location_text,
                "distance_miles": lst.distance_miles,
                "matched_bundle": lst.matched_bundle,
                "matched_bundle_names": lst.matched_bundle_names or [],
                "deal_score": lst.deal_score,
                "deal_reason": lst.deal_reason,
                "state": lst.state,
                "is_viable": bool(getattr(lst, "is_viable", True)),
                "verification_status": getattr(lst, "verification_status", "unverified") or "unverified",
                "last_verified_at": (
                    lst.last_verified_at.isoformat()
                    if getattr(lst, "last_verified_at", None)
                    else None
                ),
                "score_breakdown": dict(getattr(lst, "score_breakdown", None) or {}),
                "meets_target": meets_target,
                "pct_vs_baseline": _pct_off(lst.landed_cost_usd, item.retail_baseline_usd),
                "last_seen_at": lst.last_seen_at.isoformat() if lst.last_seen_at else None,
            }
        )

    viable_secondhand.sort(key=lambda d: (0 if d["meets_target"] else 1, d["landed_cost_usd"]))
    best_secondhand = viable_secondhand[0] if viable_secondhand else None

    # 3. Provider search frequency & run health
    rs_map = {rs.provider: rs for rs in item.run_states}
    cadence: List[Dict[str, Any]] = []
    sh_intervals: List[int] = []
    rt_intervals: List[int] = []
    last_checked_dt = None

    for pname in item.active_providers or []:
        if pname == "stock_page" and not (getattr(item, "watch_url", "") or "").strip():
            continue
        prov = get_provider(pname)
        if prov is None:
            continue
        cap = prov.capabilities
        configured = prov.is_configured(settings)
        interval_min = effective_interval_minutes(prov, item.is_hot)
        rs = rs_map.get(pname)
        last_run = rs.last_run_at if rs else None
        next_due = (last_run + timedelta(minutes=interval_min)) if last_run else None
        if last_run and (last_checked_dt is None or last_run > last_checked_dt):
            last_checked_dt = last_run
        if configured:
            if cap.market_type == "secondhand":
                sh_intervals.append(interval_min)
            else:
                rt_intervals.append(interval_min)
        cadence.append(
            {
                "provider": pname,
                "display_name": cap.display_name,
                "market_type": cap.market_type,
                "configured": configured,
                "interval_minutes": interval_min,
                "last_run_at": last_run.isoformat() if last_run else None,
                "next_due_at": next_due.isoformat() if next_due else None,
                "last_status": rs.last_status if rs else "pending",
                "last_error": rs.last_error if rs else "",
                "items_found": rs.items_found if rs else 0,
                "new_alerts": rs.new_alerts if rs else 0,
            }
        )

    new_best_price = best_retail["price_usd"] if best_retail else None
    used_best_price = best_secondhand["landed_cost_usd"] if best_secondhand else None
    hist_best_price = historical_best_retail["price_usd"] if historical_best_retail else None

    new_delta = (
        round(new_best_price - item.new_deal_target_usd, 2)
        if (new_best_price is not None and item.new_deal_target_usd is not None)
        else None
    )
    used_delta = (
        round(used_best_price - item.used_deal_target_usd, 2)
        if (used_best_price is not None and item.used_deal_target_usd is not None)
        else None
    )
    hist_vs_target = (
        round(hist_best_price - item.new_deal_target_usd, 2)
        if (hist_best_price is not None and item.new_deal_target_usd is not None)
        else None
    )
    target_gap = {
        "new_delta_usd": new_delta,
        "new_pct_above_target": (
            round((new_delta / item.new_deal_target_usd) * 100.0, 1)
            if (new_delta is not None and item.new_deal_target_usd and item.new_deal_target_usd > 0)
            else None
        ),
        "new_meets_target": bool(new_delta is not None and new_delta <= 0),
        "used_delta_usd": used_delta,
        "used_pct_above_target": (
            round((used_delta / item.used_deal_target_usd) * 100.0, 1)
            if (used_delta is not None and item.used_deal_target_usd and item.used_deal_target_usd > 0)
            else None
        ),
        "used_meets_target": bool(used_delta is not None and used_delta <= 0),
        "historical_vs_target_usd": hist_vs_target,
    }

    msrp_bm = next(
        (b for b in item.benchmarks if b.source == "msrp_induction" and b.url and not is_non_retail_source_url(b.url)),
        None,
    )
    baseline_sources: List[str] = []
    if item.watch_mode == "in_stock":
        if item.watch_url:
            baseline_sources.append(f"Detected from monitored URL ({_domain_of(item.watch_url) or item.watch_url}).")
    else:
        if msrp_bm:
            baseline_sources.append(
                f"Primary MSRP reference: ${msrp_bm.price_usd:,.2f} on {_domain_of(msrp_bm.url) or 'retailer page'}."
            )
        if bench_by_domain:
            dom_list = ", ".join(
                f"{info['name']} (${info['price_usd']:,.2f})"
                for info in list(bench_by_domain.values())[:4]
            )
            baseline_sources.append(f"Seeded retail benchmarks: {dom_list}.")
        elif retail_by_domain:
            dom_list = ", ".join(
                f"{info['name']} (${info['price_usd']:,.2f})"
                for info in list(retail_by_domain.values())[:4]
            )
            baseline_sources.append(f"Observed live retail pages: {dom_list}.")

    return {
        "id": item.id,
        "user_id": item.user_id,
        "owner": {
            "id": item.owner.id,
            "username": item.owner.username,
            "display_name": item.owner.display_name,
            "home_postal": item.owner.home_postal,
            "craigslist_site": item.owner.craigslist_site,
        } if item.owner else None,
        "name": item.name,
        "raw_request": item.raw_request,
        "category": item.category,
        "search_queries": item.search_queries or [],
        "required_tokens": item.required_tokens or [],
        "negative_keywords": item.negative_keywords or [],
        "bundle_components": item.bundle_components or [],
        "retail_baseline_usd": item.retail_baseline_usd,
        "retail_baseline_provenance": baseline_sources,
        "new_deal_target_usd": item.new_deal_target_usd,
        "used_deal_target_usd": item.used_deal_target_usd,
        "deal_likelihood": item.deal_likelihood,
        "trusted_retailers": item.trusted_retailers or [],
        "active_providers": item.active_providers or [],
        "radius_miles": item.radius_miles,
        "is_hot": item.is_hot,
        "watch_mode": getattr(item, "watch_mode", "deal"),
        "watch_url": getattr(item, "watch_url", ""),
        "last_stock_state": getattr(item, "last_stock_state", "unknown"),
        "status": item.status,
        "research_status": getattr(item, "research_status", "ready"),
        "research_error": getattr(item, "research_error", ""),
        "is_wishlisted": bool(getattr(item, "is_wishlisted", False)),
        "wishlist_visibility": getattr(item, "wishlist_visibility", "private"),
        "wishlist_notes": getattr(item, "wishlist_notes", ""),
        "gift_list_id": getattr(item, "gift_list_id", None),
        "gift_list_ids": sorted(
            {
                m.gift_list_id
                for m in (getattr(item, "gift_list_memberships", None) or [])
            }
            | ({item.gift_list_id} if getattr(item, "gift_list_id", None) else set())
        ),
        "gift_list_name": item.gift_list.name if getattr(item, "gift_list", None) else "",
        "gift_recipient_names": (
            [
                (m.gift_list.recipient_name or m.gift_list.name)
                for m in sorted(
                    (getattr(item, "gift_list_memberships", None) or []),
                    key=lambda x: x.gift_list_id,
                )
                if getattr(m, "gift_list", None) and not getattr(m.gift_list, "is_unified", False)
            ]
            or (
                [(item.gift_list.recipient_name or item.gift_list.name)]
                if getattr(item, "gift_list", None) and not getattr(item.gift_list, "is_unified", False)
                else []
            )
        ),
        "gift_recipient_name": " & ".join(
            [
                (m.gift_list.recipient_name or m.gift_list.name)
                for m in sorted(
                    (getattr(item, "gift_list_memberships", None) or []),
                    key=lambda x: x.gift_list_id,
                )
                if getattr(m, "gift_list", None) and not getattr(m.gift_list, "is_unified", False)
            ]
            or (
                [(item.gift_list.recipient_name or item.gift_list.name)]
                if getattr(item, "gift_list", None) and not getattr(item.gift_list, "is_unified", False)
                else (
                    [(item.gift_list.recipient_name or item.gift_list.name)]
                    if getattr(item, "gift_list", None)
                    else []
                )
            )
        ),
        "pinned_url": getattr(item, "pinned_url", ""),
        "variant_specs": dict(getattr(item, "variant_specs", None) or {}),
        "structured_spec": normalize_structured_spec(
            getattr(item, "structured_spec", None),
            name=item.name,
            category=item.category,
            negative_keywords=list(item.negative_keywords or []),
        ),
        "north_america_only": bool(getattr(item, "north_america_only", True)),
        "max_active_deals": int(getattr(item, "max_active_deals", 5) or 5),
        "shared_viewer_ids": sorted(
            s.viewer_user_id for s in (getattr(item, "item_shares", None) or [])
        ),
        "induction_summary": item.induction_summary,
        "image_url": item.image_url,
        "has_image": has_image,
        "image_endpoint": image_endpoint,
        "best_retail": best_retail,
        "historical_best_retail": historical_best_retail,
        "target_gap": target_gap,
        "best_secondhand": best_secondhand,
        "viable_secondhand_deals": viable_secondhand,
        "retailer_matrix": retailer_matrix,
        "cadence": cadence,
        "secondhand_interval_minutes": min(sh_intervals) if sh_intervals else None,
        "retail_interval_minutes": min(rt_intervals) if rt_intervals else None,
        "last_checked_at": last_checked_dt.isoformat() if last_checked_dt else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def build_dashboard_payload(
    session: Session, settings: Settings, user_id: Optional[int] = None
) -> Dict[str, Any]:
    """Assemble the complete companion dashboard state in a single query pass."""
    stmt = (
        select(WatchItem)
        .where(WatchItem.status != "archived")
        .options(
            selectinload(WatchItem.owner),
            selectinload(WatchItem.benchmarks),
            selectinload(WatchItem.listings),
            selectinload(WatchItem.run_states),
            selectinload(WatchItem.item_shares),
            selectinload(WatchItem.gift_list),
            selectinload(WatchItem.gift_list_memberships).selectinload(WatchItemGiftList.gift_list),
        )
        .order_by(WatchItem.id.asc())
    )
    if user_id is not None:
        stmt = stmt.where(WatchItem.user_id == user_id)
    items = session.scalars(stmt).all()
    users = session.scalars(select(User).order_by(User.id.asc())).all()
    active_owner = next((u for u in users if u.id == user_id), None) if user_id is not None else None

    gaps = session.scalars(
        select(ProviderGap).order_by(ProviderGap.occurrences.desc(), ProviderGap.domain.asc())
    ).all()
    gap_map = {g.domain.lower().removeprefix("www."): g for g in gaps}

    provs = list_providers(settings)
    month = utcnow().strftime("%Y-%m")
    usages = session.scalars(
        select(ApiUsageLog).where(ApiUsageLog.period_month == month)
    ).all()
    usage_map = {u.provider: u for u in usages}

    enriched_items = [build_item_companion_view(it, gap_map, settings) for it in items]

    all_secondhand_deals: List[Dict[str, Any]] = []
    below_target_count = 0
    best_discount_pct: Optional[float] = None

    for it in enriched_items:
        if it["best_retail"] and it["best_retail"].get("meets_target"):
            below_target_count += 1
        for candidate in (it["best_retail"], it["best_secondhand"]):
            if candidate and candidate.get("pct_vs_baseline") is not None:
                pct = candidate["pct_vs_baseline"]
                if best_discount_pct is None or pct > best_discount_pct:
                    best_discount_pct = pct
        for d in it["viable_secondhand_deals"]:
            all_secondhand_deals.append(
                {
                    **d,
                    "used_deal_target_usd": it["used_deal_target_usd"],
                    "retail_baseline_usd": it["retail_baseline_usd"],
                    "image_endpoint": it["image_endpoint"],
                }
            )

    all_secondhand_deals.sort(
        key=lambda d: (0 if d["meets_target"] else 1, -d["deal_score"], d["landed_cost_usd"])
    )

    provider_rows = []
    for p in provs:
        u = usage_map.get(p["name"])
        provider_rows.append(
            {
                **p,
                "calls_this_month": u.calls_count if u else 0,
                "spent_this_month_usd": u.estimated_cost_usd if u else 0.0,
            }
        )

    gap_rows = [
        {
            "id": g.id,
            "domain": g.domain,
            "retailer_name": g.retailer_name,
            "recommended_by": g.recommended_by,
            "reason": g.reason,
            "sample_item": g.sample_item,
            "status": g.status,
            "occurrences": g.occurrences,
            "last_seen_at": g.last_seen_at.isoformat() if g.last_seen_at else None,
        }
        for g in gaps
    ]

    user_rows = [
        {
            "id": u.id,
            "username": u.username,
            "display_name": u.display_name,
            "home_postal": u.home_postal,
            "craigslist_site": u.craigslist_site,
            "facebook_city_slug": u.facebook_city_slug,
            "is_admin": u.is_admin,
        }
        for u in users
    ]
    gl_stmt = (
        select(GiftList)
        .options(selectinload(GiftList.collaborators))
        .order_by(GiftList.name.asc(), GiftList.id.asc())
    )
    if user_id is not None:
        gl_stmt = gl_stmt.where(
            (GiftList.owner_user_id == user_id)
            | GiftList.collaborators.any(GiftListCollaborator.user_id == user_id)
        )
    gift_lists_rows = session.scalars(gl_stmt).all()
    worker_base = (settings.cf_wishlist_worker_url or "").strip().rstrip("/")
    gift_lists = [
        {
            "id": gl.id,
            "name": gl.name,
            "recipient_name": gl.recipient_name,
            "public_token": gl.public_token,
            "allow_claim": bool(gl.allow_claim),
            "is_unified": bool(getattr(gl, "is_unified", False)),
            "is_owner": user_id is None or gl.owner_user_id == user_id,
            "collaborator_user_ids": sorted(
                c.user_id for c in (getattr(gl, "collaborators", None) or [])
            ),
            "share_url": f"{worker_base}/?s={gl.public_token}" if (worker_base and gl.public_token) else "",
            "item_count": (
                sum(1 for i in enriched_items if (i.get("gift_list_ids") or []))
                if getattr(gl, "is_unified", False)
                else sum(1 for i in enriched_items if gl.id in (i.get("gift_list_ids") or []))
            ),
        }
        for gl in gift_lists_rows
    ]

    return {
        "home_postal": active_owner.home_postal if active_owner else settings.home_postal,
        "users": user_rows,
        "gift_lists": gift_lists,
        "summary": {
            "watches_total": len(enriched_items),
            "watches_active": sum(1 for i in enriched_items if i["status"] == "active"),
            "watches_hot": sum(1 for i in enriched_items if i["is_hot"] and i["status"] == "active"),
            "viable_secondhand_count": len(all_secondhand_deals),
            "below_target_retail_count": below_target_count,
            "best_discount_pct": best_discount_pct,
            "open_gaps_count": sum(1 for g in gap_rows if g["status"] == "open"),
            "providers_configured": sum(1 for p in provs if p["configured"]),
            "providers_total": len(provs),
        },
        "items": enriched_items,
        "all_secondhand_deals": all_secondhand_deals,
        "providers": provider_rows,
        "provider_gaps": gap_rows,
        "hermes": build_hermes_status_payload(session),
    }


def _serialize_hermes_activity(row: HermesActivity, now_dt=None) -> Dict[str, Any]:
    ref_now = now_dt or utcnow()
    elapsed = (
        row.duration_seconds
        if row.duration_seconds is not None
        else max(0.0, round((ref_now - row.started_at).total_seconds(), 1))
    )
    return {
        "id": row.id,
        "operation": row.operation,
        "status": row.status,
        "detail": row.detail,
        "target_domain": row.target_domain,
        "watch_item_id": row.watch_item_id,
        "started_at": row.started_at.isoformat() if row.started_at else None,
        "finished_at": row.finished_at.isoformat() if row.finished_at else None,
        "duration_seconds": elapsed,
    }


def build_hermes_status_payload(session: Session, limit: int = 25) -> Dict[str, Any]:
    """Return current Hermes operation state and recent task duration log."""
    rows = session.scalars(
        select(HermesActivity)
        .order_by(HermesActivity.started_at.desc(), HermesActivity.id.desc())
        .limit(limit)
    ).all()
    now_dt = utcnow()
    history = [_serialize_hermes_activity(r, now_dt=now_dt) for r in rows]
    running = next((h for h in history if h["status"] == "running"), None)
    current = running or {
        "id": None,
        "operation": "idle",
        "status": "idle",
        "detail": "Idle — awaiting next scheduled check or task",
        "target_domain": "",
        "watch_item_id": None,
        "started_at": history[0]["finished_at"] if history else None,
        "finished_at": None,
        "duration_seconds": 0.0,
    }
    return {"current": current, "history": history}


def build_wishlist_payload(
    session: Session, settings: Settings, viewer_user_id: Optional[int]
) -> Dict[str, Any]:
    """Assemble owner wishlist settings + shared friends/family wishlists with zero spoiler leaks."""
    gaps = session.scalars(select(ProviderGap)).all()
    gap_map = {g.domain.lower().removeprefix("www."): g for g in gaps}

    stmt = (
        select(WatchItem)
        .where(
            WatchItem.status != "archived",
            (
                WatchItem.is_wishlisted.is_(True)
                | WatchItem.gift_list_id.is_not(None)
                | WatchItem.gift_list_memberships.any()
            ),
        )
        .options(
            selectinload(WatchItem.owner),
            selectinload(WatchItem.benchmarks),
            selectinload(WatchItem.listings),
            selectinload(WatchItem.run_states),
            selectinload(WatchItem.item_shares),
            selectinload(WatchItem.claim),
            selectinload(WatchItem.gift_list),
            selectinload(WatchItem.gift_list_memberships).selectinload(WatchItemGiftList.gift_list),
        )
        .order_by(WatchItem.updated_at.desc(), WatchItem.id.desc())
    )
    items = session.scalars(stmt).all()

    mine: List[Dict[str, Any]] = []
    shared_by_owner: Dict[int, Dict[str, Any]] = {}
    gift_items_by_list: Dict[int, List[Dict[str, Any]]] = {}
    unified_gift_items: List[Dict[str, Any]] = []
    circle_cache: Dict[int, set[int]] = {}

    accessible_gl_rows = (
        session.scalars(
            select(GiftList)
            .where(
                (GiftList.owner_user_id == viewer_user_id)
                | GiftList.collaborators.any(GiftListCollaborator.user_id == viewer_user_id)
            )
            .options(selectinload(GiftList.collaborators))
            .order_by(GiftList.name.asc(), GiftList.id.asc())
        ).all()
        if viewer_user_id is not None
        else []
    )
    accessible_gl_ids = {gl.id for gl in accessible_gl_rows}
    accessible_owner_ids = {gl.owner_user_id for gl in accessible_gl_rows}

    for it in items:
        item_gl_ids = sorted(
            {m.gift_list_id for m in (getattr(it, "gift_list_memberships", None) or [])}
            | ({it.gift_list_id} if it.gift_list_id is not None else set())
        )
        if item_gl_ids:
            # Secret gift list items stay isolated from personal & circle wishlists,
            # but are visible to the item owner and any co-manager on those gift lists.
            can_manage_gift = viewer_user_id is not None and (
                it.user_id == viewer_user_id or any(gid in accessible_gl_ids for gid in item_gl_ids)
            )
            if can_manage_gift:
                view = build_item_companion_view(it, gap_map, settings)
                if it.user_id in accessible_owner_ids or it.user_id == viewer_user_id:
                    unified_gift_items.append(view)
                for gid in item_gl_ids:
                    if gid in accessible_gl_ids:
                        gift_items_by_list.setdefault(gid, []).append(view)
            continue
        if viewer_user_id is not None and it.user_id == viewer_user_id:
            # Strict anti-spoiler invariant: never attach claim info to owner items.
            mine.append(build_item_companion_view(it, gap_map, settings))
            continue

        if viewer_user_id is None or it.user_id is None:
            continue
        if it.user_id not in circle_cache:
            circle_cache[it.user_id] = get_owner_circle_viewer_ids(session, it.user_id)
        item_share_ids = {s.viewer_user_id for s in (it.item_shares or [])}
        if not can_viewer_see_wishlist_item(
            session,
            it,
            viewer_user_id,
            owner_circle_ids=circle_cache[it.user_id],
            item_share_ids=item_share_ids,
        ):
            continue

        view = build_item_companion_view(it, gap_map, settings)
        claim_info = serialize_anonymous_claim_for_viewer(it, it.claim, viewer_user_id)
        view["claim"] = claim_info
        owner_group = shared_by_owner.setdefault(
            it.user_id,
            {
                "owner": view["owner"]
                or {"id": it.user_id, "username": "user", "display_name": "Family Member"},
                "items": [],
            },
        )
        owner_group["items"].append(view)

    viewer_circle = (
        sorted(get_owner_circle_viewer_ids(session, viewer_user_id))
        if viewer_user_id is not None
        else []
    )
    viewer_obj = session.get(User, viewer_user_id) if viewer_user_id is not None else None
    worker_base = (settings.cf_wishlist_worker_url or "").strip().rstrip("/")
    gift_lists_out: List[Dict[str, Any]] = []
    if viewer_user_id is not None:
        for gl in accessible_gl_rows:
            is_uni = bool(getattr(gl, "is_unified", False))
            gl_items = (
                [
                    v
                    for v in unified_gift_items
                    if any(
                        gid in {g.id for g in accessible_gl_rows if g.owner_user_id == gl.owner_user_id}
                        for gid in (v.get("gift_list_ids") or [])
                    )
                ]
                if is_uni
                else gift_items_by_list.get(gl.id, [])
            )
            gift_lists_out.append(
                {
                    "id": gl.id,
                    "name": gl.name,
                    "recipient_name": gl.recipient_name,
                    "public_token": gl.public_token,
                    "allow_claim": bool(gl.allow_claim),
                    "is_unified": is_uni,
                    "is_owner": gl.owner_user_id == viewer_user_id,
                    "collaborator_user_ids": sorted(
                        c.user_id for c in (getattr(gl, "collaborators", None) or [])
                    ),
                    "share_url": (
                        f"{worker_base}/?s={gl.public_token}"
                        if (worker_base and gl.public_token)
                        else ""
                    ),
                    "items": gl_items,
                }
            )
    return {
        "mine": mine,
        "shared": list(shared_by_owner.values()),
        "gift_lists": gift_lists_out,
        "circle_viewer_ids": viewer_circle,
        "default_wishlist_visibility": (
            viewer_obj.default_wishlist_visibility if viewer_obj else "private"
        ),
    }

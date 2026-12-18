"""Background scan scheduler, deduplication persistence, and feedback transitions."""

import asyncio
import hashlib
import logging
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, List, Optional
from urllib.parse import urlparse

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from argos.config import Settings, get_settings
from argos.db import get_session
from argos.geo import haversine_miles, resolve_city_state_coords, settings_for_user
from argos.inductor import upsert_provider_gap
from argos.providers.link_resolver import domain_of
from argos.models import (
    ApiUsageLog,
    FeedbackEvent,
    Listing,
    PriceBenchmark,
    ProviderGap,
    ProviderRunState,
    WatchItem,
    utcnow,
)
from argos.providers.base import BaseProvider, RawListing
from argos.providers.registry import get_provider, load_all_providers
from argos.providers.vendor_verifier import verify_deal_at_vendor
from argos.job_queue import (
    claim_next_job,
    complete_job,
    default_worker_id,
    enqueue_job,
    fail_job,
    queue_for_provider,
    reclaim_stale_jobs,
)
from argos.specs import sync_listing_viability
from argos.scoring import EvaluationResult, evaluate_listing, should_notify, vet_deal_with_ai

logger = logging.getLogger(__name__)

AlertCallback = Callable[[int, int, str], Awaitable[Optional[int]]]


def effective_interval_minutes(provider: BaseProvider, is_hot: bool) -> int:
    """Return provider check cadence capped at 24h (1440m) maximum."""
    cap = provider.capabilities
    raw = cap.hot_interval_minutes if is_hot else cap.normal_interval_minutes
    return min(1440, max(5, raw))


def is_due(
    run_state: Optional[ProviderRunState], interval_minutes: int, now: Optional[datetime] = None
) -> bool:
    """Return True if a provider check is due for an item."""
    if run_state is None or run_state.last_run_at is None:
        return True
    current_now = now or utcnow()
    return (current_now - run_state.last_run_at) >= timedelta(minutes=interval_minutes)


def apply_listing_feedback(
    session: Session,
    listing_id: int,
    action: str,
    settings: Settings,
    notes: str = "",
) -> Optional[dict]:
    """Transition listing state from user quiesce/bought feedback."""
    listing = session.get(Listing, listing_id)
    if not listing:
        return None
    item = session.get(WatchItem, listing.watch_item_id)
    action_clean = action.strip().lower()
    now = utcnow()

    state_map = {
        "price": "quiesced_price",
        "not_good_enough": "quiesced_price",
        "too_expensive": "quiesced_price",
        "distance": "quiesced_distance",
        "too_far": "quiesced_distance",
        "timing": "quiesced_timing",
        "bad_timing": "quiesced_timing",
        "snooze_timing": "quiesced_timing",
        "wrong": "quiesced_wrong_item",
        "wrong_item": "quiesced_wrong_item",
        "expired": "quiesced_expired",
        "dead_link": "quiesced_expired",
        "oos": "quiesced_expired",
        "sold": "quiesced_expired",
        "unavailable": "quiesced_expired",
        "false_positive": "quiesced_false_positive",
        "fp": "quiesced_false_positive",
        "scrape_issue": "quiesced_false_positive",
        "bad_scrape": "quiesced_false_positive",
        "scrape_bug": "quiesced_false_positive",
        "wrong_price": "quiesced_false_positive",
        "great_deal": "great_deal",
        "good_deal": "great_deal",
        "bought": "bought",
    }
    new_state = state_map.get(action_clean)
    if not new_state:
        raise ValueError(f"Unknown feedback action: {action}")

    listing.state = new_state
    if new_state == "quiesced_expired":
        listing.verification_status = "dead"
    if listing.last_notified_price_usd is None:
        listing.last_notified_price_usd = listing.landed_cost_usd
    sync_listing_viability(listing, now_dt=now)

    if new_state == "quiesced_timing":
        listing.snooze_until = now + timedelta(days=settings.timing_snooze_days)
    elif new_state == "bought" and item is not None:
        item.status = "archived"

    gap_id = None
    gap_domain = None
    added_negatives: List[str] = []
    new_radius_miles: Optional[int] = None
    recorded_notes = notes.strip()

    if action_clean in ("scrape_issue", "bad_scrape", "scrape_bug", "wrong_price"):
        gap_dom = domain_of(listing.url) or listing.provider
        gap_reason = (
            f"User reported scrape issue via {listing.provider} "
            f"(scraped ${listing.landed_cost_usd:.2f} at {listing.url[:100]})"
        )
        if recorded_notes:
            gap_reason = f"{gap_reason} — {recorded_notes}"
        gap = upsert_provider_gap(
            session,
            domain=gap_dom,
            retailer_name=listing.location_text or gap_dom,
            recommended_by=f"user_scrape_report:{listing.provider}",
            reason=gap_reason,
            sample_item=item.name if item else listing.title,
            reopen=True,
        )
        session.flush()
        gap_id = gap.id
        gap_domain = gap.domain

    elif new_state == "quiesced_wrong_item" and item is not None and recorded_notes:
        existing_negs = [str(k).lower() for k in (item.negative_keywords or [])]
        updated_negs = list(item.negative_keywords or [])
        for part in recorded_notes.split(","):
            tok = part.strip().lower()
            if tok and tok not in existing_negs:
                existing_negs.append(tok)
                updated_negs.append(tok)
                added_negatives.append(tok)
        if added_negatives:
            item.negative_keywords = updated_negs
            item.updated_at = now

    elif new_state == "quiesced_expired":
        clean_url = (listing.url or "").strip()
        if clean_url:
            session.execute(
                delete(PriceBenchmark).where(
                    PriceBenchmark.watch_item_id == listing.watch_item_id,
                    PriceBenchmark.url == clean_url,
                )
            )
        if listing.provider not in ("craigslist", "facebook_browser", "reddit_classifieds"):
            gap_dom = domain_of(listing.url) or listing.provider
            session.flush()
            oos_count = sum(
                1
                for row in session.scalars(
                    select(Listing).where(
                        Listing.provider == listing.provider,
                        Listing.state == "quiesced_expired",
                    )
                ).all()
                if (domain_of(row.url) or row.provider) == gap_dom
            )
            if oos_count >= 2:
                gap = upsert_provider_gap(
                    session,
                    domain=gap_dom,
                    retailer_name=listing.location_text or gap_dom,
                    recommended_by=f"user_oos_report:{listing.provider}",
                    reason=f"Scraper repeatedly surfaced out-of-stock/expired listings ({oos_count}x)",
                    sample_item=item.name if item else listing.title,
                    reopen=True,
                )
                session.flush()
                gap_id = gap.id
                gap_domain = gap.domain

    elif new_state == "quiesced_distance" and item is not None and listing.distance_miles is not None:
        if listing.distance_miles < item.radius_miles:
            item.radius_miles = max(10, int(listing.distance_miles) - 5)
            item.updated_at = now
            new_radius_miles = item.radius_miles

    elif new_state == "quiesced_price" and item is not None:
        is_secondhand = listing.condition in ("used", "open_box") or listing.provider in (
            "craigslist",
            "ebay",
            "facebook_browser",
            "reddit_classifieds",
        )
        target = item.used_deal_target_usd if is_secondhand else item.new_deal_target_usd
        if target and listing.landed_cost_usd <= target:
            hint = f"[target_calibration_hint: rejected ${listing.landed_cost_usd:.2f} <= target ${target:.2f}]"
            recorded_notes = f"{recorded_notes} {hint}".strip()

    elif new_state == "bought" and item is not None:
        low_notes = recorded_notes.lower()
        if low_notes not in ("prefer not to share", "private", "skip", "no"):
            paid_val: Optional[float] = None
            if recorded_notes:
                cleaned = recorded_notes.replace("$", "").replace(",", "").strip()
                try:
                    v = float(cleaned)
                    if v > 0:
                        paid_val = round(v, 2)
                except ValueError:
                    paid_val = None
            if paid_val is None and listing.landed_cost_usd and listing.landed_cost_usd > 0:
                paid_val = round(float(listing.landed_cost_usd), 2)
            if paid_val is not None:
                is_secondhand = listing.condition in ("used", "open_box") or listing.provider in (
                    "craigslist",
                    "ebay",
                    "facebook_browser",
                    "reddit_classifieds",
                )
                session.add(
                    PriceBenchmark(
                        watch_item_id=listing.watch_item_id,
                        source="user_purchased",
                        market_type="used" if is_secondhand else "new",
                        price_usd=paid_val,
                        shipping_usd=0.0,
                        url=listing.url,
                        title=listing.title,
                    )
                )

    session.add(
        FeedbackEvent(
            listing_id=listing.id,
            watch_item_id=listing.watch_item_id,
            action=action_clean,
            notes=recorded_notes[:500],
        )
    )
    session.flush()
    return {
        "listing_id": listing.id,
        "watch_item_id": listing.watch_item_id,
        "state": listing.state,
        "snooze_until": listing.snooze_until.isoformat() if listing.snooze_until else None,
        "watch_status": item.status if item else None,
        "provider_gap_id": gap_id,
        "provider_gap_domain": gap_domain,
        "added_negative_keywords": added_negatives,
        "new_radius_miles": new_radius_miles,
    }


def _current_month() -> str:
    return utcnow().strftime("%Y-%m")


def _can_afford_provider(session: Session, provider: BaseProvider, settings: Settings) -> bool:
    cost = provider.capabilities.estimated_cost_per_call_usd
    if cost <= 0:
        return True
    return True


def _record_api_usage(session: Session, provider: BaseProvider, api_calls: int) -> None:
    if api_calls <= 0:
        return
    month = _current_month()
    name = provider.capabilities.name
    cost = round(provider.capabilities.estimated_cost_per_call_usd * api_calls, 4)
    usage = session.scalar(
        select(ApiUsageLog).where(
            ApiUsageLog.provider == name,
            ApiUsageLog.period_month == month,
        )
    )
    if usage:
        usage.calls_count += api_calls
        usage.estimated_cost_usd = round(usage.estimated_cost_usd + cost, 4)
        usage.updated_at = utcnow()
    else:
        session.add(
            ApiUsageLog(
                provider=name,
                period_month=month,
                calls_count=api_calls,
                estimated_cost_usd=cost,
            )
        )


def enforce_top_deals_cap(session: Session, item: WatchItem, now: datetime) -> set[int]:
    """Keep only the top N active deals for a deal-mode watch, retiring outcompeted rows."""
    if getattr(item, "watch_mode", "deal") != "deal":
        return set()
    cap = int(getattr(item, "max_active_deals", 5) or 0)
    if cap <= 0:
        return set()
    active_rows = session.scalars(
        select(Listing)
        .where(
            Listing.watch_item_id == item.id,
            Listing.state.in_(("new", "notified")),
            Listing.provider.in_(("craigslist", "ebay", "facebook_browser", "reddit_classifieds")),
        )
        .order_by(
            Listing.deal_score.desc(),
            Listing.landed_cost_usd.asc(),
            Listing.id.desc(),
        )
    ).all()
    if len(active_rows) <= cap:
        return set()
    demoted: set[int] = set()
    for row in active_rows[cap:]:
        row.state = "quiesced_outcompeted"
        row.last_seen_at = now
        sync_listing_viability(row, now_dt=now)
        demoted.add(row.id)
    return demoted


async def run_provider_for_item(
    watch_item_id: int,
    provider_name: str,
    settings: Settings,
    alert_cb: Optional[AlertCallback] = None,
) -> dict:
    """Execute one provider check for a watch item, persist results, and trigger alerts."""
    provider = get_provider(provider_name)
    if provider is None or not provider.is_configured(settings):
        return {"provider": provider_name, "skipped": True, "reason": "unconfigured"}

    with get_session() as session:
        item = session.get(WatchItem, watch_item_id)
        if not item:
            return {"provider": provider_name, "skipped": True, "reason": "missing_item"}
        if not _can_afford_provider(session, provider, settings):
            return {"provider": provider_name, "skipped": True, "reason": "budget_exhausted"}
        eff_settings = settings_for_user(settings, item.owner)
        # Detach snapshot values needed for async HTTP search outside session lock.
        item_snapshot = WatchItem(
            id=item.id,
            name=item.name,
            raw_request=item.raw_request,
            category=item.category,
            search_queries=list(item.search_queries or []),
            required_tokens=list(item.required_tokens or []),
            negative_keywords=list(item.negative_keywords or []),
            bundle_components=list(item.bundle_components or []),
            retail_baseline_usd=item.retail_baseline_usd,
            new_deal_target_usd=item.new_deal_target_usd,
            used_deal_target_usd=item.used_deal_target_usd,
            trusted_retailers=list(item.trusted_retailers or []),
            radius_miles=item.radius_miles,
            is_hot=item.is_hot,
            watch_mode=getattr(item, "watch_mode", "deal"),
            watch_url=getattr(item, "watch_url", ""),
            last_stock_state=getattr(item, "last_stock_state", "unknown"),
            status=item.status,
        )

    try:
        result = await asyncio.wait_for(
            provider.search(item_snapshot, eff_settings),
            timeout=120.0,
        )
    except asyncio.TimeoutError:
        from argos.providers.base import ProviderResult

        logger.warning(
            "Provider %s timed out after 120s for item=%s; skipping",
            provider_name,
            watch_item_id,
        )
        result = ProviderResult(
            listings=[],
            api_calls=1,
            error=f"{provider_name} timed out after 120s",
        )

    # Evaluate candidates (calling optional Ollama vet outside DB transaction).
    evaluated: List[tuple] = []
    for raw in result.listings:
        if (
            provider.capabilities.supports_geo
            and raw.distance_miles is None
            and raw.location_text
            and eff_settings.home_lat is not None
            and eff_settings.home_lon is not None
        ):
            loc_coords = await resolve_city_state_coords(raw.location_text)
            if loc_coords is not None:
                raw.distance_miles = haversine_miles(
                    eff_settings.home_lat, eff_settings.home_lon, loc_coords[0], loc_coords[1]
                )
        ev = evaluate_listing(raw, item_snapshot, eff_settings)
        if ev.passed:
            _ok_vendor, _v_reason, ev = await verify_deal_at_vendor(raw, item_snapshot, ev, eff_settings)
        if ev.passed:
            ev = await vet_deal_with_ai(raw, item_snapshot, ev, eff_settings)
        evaluated.append((raw, ev))

    pending_alerts: List[tuple[int, str]] = []
    now = utcnow()
    with get_session() as session:
        item = session.get(WatchItem, watch_item_id)
        if not item:
            return {"provider": provider_name, "skipped": True, "reason": "deleted"}

        for gap in result.gaps:
            upsert_provider_gap(
                session=session,
                domain=gap.get("domain", ""),
                retailer_name=gap.get("retailer_name", ""),
                recommended_by=gap.get("recommended_by", provider_name),
                reason=gap.get("reason", ""),
                sample_item=gap.get("sample_item", item.name),
            )

        _record_api_usage(session, provider, result.api_calls)

        if provider_name == "stock_page":
            if result.error is None and not result.listings:
                item.last_stock_state = "out_of_stock"
                existing_stock = session.scalars(
                    select(Listing).where(
                        Listing.watch_item_id == item.id,
                        Listing.provider == "stock_page",
                    )
                ).all()
                for st_lst in existing_stock:
                    if st_lst.state not in ("bought", "quiesced_wrong_item", "quiesced_false_positive"):
                        st_lst.state = "out_of_stock"
                        st_lst.verification_status = "dead"
                        st_lst.last_seen_at = now
                        sync_listing_viability(st_lst, now_dt=now)
            elif any(ev.passed for _, ev in evaluated):
                item.last_stock_state = "in_stock"

        for raw, ev in evaluated:
            existing = session.scalar(
                select(Listing).where(
                    Listing.watch_item_id == item.id,
                    Listing.provider == raw.provider,
                    Listing.external_id == raw.external_id,
                )
            )
            notify, notify_reason = should_notify(
                existing, ev.landed_cost_usd, ev, settings, now=now
            )
            if notify and not getattr(raw, "is_verified", True):
                notify = False
                ev_reason = f"{ev.reason} [unverified snippet — alert suppressed]"
            else:
                ev_reason = ev.reason
            price_val = float(raw.price_usd) if raw.price_usd is not None else 0.0
            ship_val = float(raw.shipping_usd or 0.0)

            if existing:
                existing.url = raw.url
                existing.title = raw.title
                existing.description = raw.description[:2000]
                existing.price_usd = price_val
                existing.shipping_usd = ship_val
                existing.landed_cost_usd = ev.landed_cost_usd
                existing.condition = raw.condition
                existing.location_text = raw.location_text[:255]
                existing.distance_miles = raw.distance_miles
                existing.image_url = raw.image_url
                existing.matched_bundle = ev.matched_bundle
                existing.matched_bundle_names = ev.matched_bundle_names
                existing.deal_score = ev.deal_score
                existing.deal_reason = ev_reason
                existing.score_breakdown = dict(getattr(ev, "score_breakdown", None) or {})
                existing.verification_status = (
                    "verified_live" if getattr(raw, "is_verified", True) else "unverified"
                )
                if getattr(raw, "is_verified", True):
                    existing.last_verified_at = now
                existing.last_seen_at = now
                if existing.state == "new" and not (ev.passed and getattr(raw, "is_verified", True)):
                    existing.state = "ignored"
                sync_listing_viability(existing, now_dt=now)
                target_listing = existing
            else:
                target_listing = Listing(
                    watch_item_id=item.id,
                    provider=raw.provider,
                    external_id=raw.external_id,
                    url=raw.url,
                    title=raw.title,
                    description=raw.description[:2000],
                    price_usd=price_val,
                    shipping_usd=ship_val,
                    landed_cost_usd=ev.landed_cost_usd,
                    condition=raw.condition,
                    location_text=raw.location_text[:255],
                    distance_miles=raw.distance_miles,
                    image_url=raw.image_url,
                    matched_bundle=ev.matched_bundle,
                    matched_bundle_names=ev.matched_bundle_names,
                    deal_score=ev.deal_score,
                    deal_reason=ev_reason,
                    score_breakdown=dict(getattr(ev, "score_breakdown", None) or {}),
                    verification_status=(
                        "verified_live" if getattr(raw, "is_verified", True) else "unverified"
                    ),
                    last_verified_at=now if getattr(raw, "is_verified", True) else None,
                    state="new" if (ev.passed and getattr(raw, "is_verified", True)) else "ignored",
                    first_seen_at=now,
                    last_seen_at=now,
                )
                sync_listing_viability(target_listing, now_dt=now)
                session.add(target_listing)
                session.flush()

            if notify:
                pending_alerts.append((target_listing.id, notify_reason))

            # Auto-resolve any open ProviderGap if this URL yielded a real price.
            if price_val > 0 and raw.url:
                dom = urlparse(raw.url).netloc.lower().removeprefix("www.")
                if dom:
                    gap = session.scalar(
                        select(ProviderGap).where(
                            ProviderGap.domain == dom, ProviderGap.status == "open"
                        )
                    )
                    if gap:
                        gap.status = "resolved"
                        gap.last_seen_at = now

        demoted_ids = enforce_top_deals_cap(session, item, now)
        if demoted_ids:
            pending_alerts = [(lid, rsn) for (lid, rsn) in pending_alerts if lid not in demoted_ids]

        # Re-verify up to 3 older active listings from this provider that weren't refreshed in this scan
        # so dead/deleted/sold links are automatically retired to quiesced_expired.
        stale_candidates: List[tuple[int, str]] = []
        if result.error is None and provider_name != "stock_page":
            seen_ext_ids = {raw.external_id for raw, _ in evaluated}
            stale_rows = session.scalars(
                select(Listing)
                .where(
                    Listing.watch_item_id == item.id,
                    Listing.provider == provider_name,
                    Listing.state.in_(("new", "notified")),
                    Listing.last_seen_at < (now - timedelta(hours=6)),
                )
                .order_by(Listing.last_seen_at.asc())
                .limit(5)
            ).all()
            for sr in stale_rows:
                if sr.external_id not in seen_ext_ids and sr.url:
                    stale_candidates.append((sr.id, sr.url))
                if len(stale_candidates) >= 3:
                    break

        run_state = session.scalar(
            select(ProviderRunState).where(
                ProviderRunState.watch_item_id == item.id,
                ProviderRunState.provider == provider_name,
            )
        )
        if not run_state:
            run_state = ProviderRunState(watch_item_id=item.id, provider=provider_name)
            session.add(run_state)
        run_state.last_run_at = now
        run_state.last_status = "error" if result.error else "ok"
        run_state.last_error = (result.error or "")[:500]
        run_state.items_found = len(result.listings)
        run_state.new_alerts = len(pending_alerts)

    # Dispatch Telegram alerts outside DB transaction, then mark notified.
    sent_count = 0
    for listing_id, alert_reason in pending_alerts:
        msg_id: Optional[int] = None
        if alert_cb is not None:
            try:
                msg_id = await alert_cb(watch_item_id, listing_id, alert_reason)
            except Exception as exc:
                logger.warning("Alert callback failed for listing %s: %s", listing_id, exc)
        with get_session() as session:
            listing = session.get(Listing, listing_id)
            if listing:
                listing.state = "notified"
                listing.last_notified_price_usd = listing.landed_cost_usd
                listing.snooze_until = None
                if msg_id is not None:
                    listing.telegram_message_id = msg_id
        sent_count += 1

    if stale_candidates:
        from argos.providers.stock_page import parse_stock_page
        from argos.providers.vendor_verifier import _looks_dead, fetch_vendor_page_html

        expired_ids: List[tuple[int, str]] = []
        verified_live_ids: List[int] = []
        for stale_id, stale_url in stale_candidates:
            try:
                if provider_name == "facebook_browser":
                    from argos.providers.facebook_browser import check_facebook_listing_live

                    fb_live = await asyncio.wait_for(
                        check_facebook_listing_live(stale_url, eff_settings),
                        timeout=30.0,
                    )
                    if fb_live is False:
                        expired_ids.append((stale_id, "expired_on_recheck:fb_unavailable"))
                    elif fb_live is True:
                        verified_live_ids.append(stale_id)
                    continue
                st_code, st_html, st_final = await fetch_vendor_page_html(stale_url)
                if _looks_dead(st_code, st_html):
                    expired_ids.append((stale_id, f"expired_on_recheck:{st_code or 'dead'}"))
                elif st_code == 200 and st_html:
                    parsed_st = parse_stock_page(st_html, st_final or stale_url)
                    if parsed_st.in_stock is False:
                        expired_ids.append((stale_id, "expired_on_recheck:out_of_stock"))
                    else:
                        verified_live_ids.append(stale_id)
            except Exception as exc:
                logger.debug("Stale link recheck error for listing %s: %s", stale_id, exc)
        if expired_ids or verified_live_ids:
            with get_session() as session:
                recheck_now = utcnow()
                for exp_id, exp_reason in expired_ids:
                    row = session.get(Listing, exp_id)
                    if row and row.state in ("new", "notified"):
                        row.state = "quiesced_expired"
                        row.verification_status = "dead"
                        row.deal_reason = exp_reason
                        row.last_seen_at = recheck_now
                        sync_listing_viability(row, now_dt=recheck_now)
                for live_id in verified_live_ids:
                    row = session.get(Listing, live_id)
                    if row:
                        row.verification_status = "verified_live"
                        row.last_verified_at = recheck_now
                        sync_listing_viability(row, now_dt=recheck_now)

    return {
        "provider": provider_name,
        "skipped": False,
        "items_found": len(result.listings),
        "new_alerts": sent_count,
        "gaps_logged": len(result.gaps),
        "error": result.error,
    }


async def run_item_scan_now(
    watch_item_id: int,
    settings: Optional[Settings] = None,
    alert_cb: Optional[AlertCallback] = None,
) -> dict:
    """Immediately scan all configured providers for a watch item."""
    cfg = settings or get_settings()
    load_all_providers()

    with get_session() as session:
        item = session.get(WatchItem, watch_item_id)
        if not item:
            raise ValueError(f"WatchItem {watch_item_id} not found")
        provider_names = list(item.active_providers or [])

    results: List[dict] = []
    total_found = 0
    total_alerts = 0
    errors: List[str] = []

    for pname in provider_names:
        res = await run_provider_for_item(watch_item_id, pname, cfg, alert_cb=alert_cb)
        results.append(res)
        if not res.get("skipped"):
            total_found += int(res.get("items_found", 0))
            total_alerts += int(res.get("new_alerts", 0))
            if res.get("error"):
                errors.append(f"{pname}: {res['error']}")

    return {
        "watch_item_id": watch_item_id,
        "providers": results,
        "items_found": total_found,
        "new_alerts": total_alerts,
        "errors": errors,
    }


async def ingest_external_listing(
    raw: RawListing,
    settings: Settings,
    watch_item_id: Optional[int] = None,
    alert_cb: Optional[AlertCallback] = None,
) -> dict:
    """Evaluate and persist an externally pushed listing (FB saved-search email, shortcut, etc.)."""
    if not raw.external_id:
        raw.external_id = hashlib.sha1((raw.url or raw.title).encode("utf-8")).hexdigest()[:20]

    with get_session() as session:
        if watch_item_id is not None:
            it = session.get(WatchItem, watch_item_id)
            items = [it] if it else []
        else:
            items = session.scalars(select(WatchItem).where(WatchItem.status == "active")).all()
        snapshots = [
            WatchItem(
                id=it.id,
                name=it.name,
                raw_request=it.raw_request,
                category=it.category,
                search_queries=list(it.search_queries or []),
                required_tokens=list(it.required_tokens or []),
                negative_keywords=list(it.negative_keywords or []),
                bundle_components=list(it.bundle_components or []),
                retail_baseline_usd=it.retail_baseline_usd,
                new_deal_target_usd=it.new_deal_target_usd,
                used_deal_target_usd=it.used_deal_target_usd,
                trusted_retailers=list(it.trusted_retailers or []),
                variant_specs=getattr(it, "variant_specs", None),
                watch_mode=getattr(it, "watch_mode", "deal"),
                radius_miles=it.radius_miles,
                is_hot=it.is_hot,
                status=it.status,
            )
            for it in items
        ]

    matched_evals: List[tuple[WatchItem, EvaluationResult, bool]] = []
    is_retail_ingest = raw.market_type == "retail" or raw.condition == "new"
    for snap in snapshots:
        ev = evaluate_listing(raw, snap, settings)
        if ev.passed:
            ev = await vet_deal_with_ai(raw, snap, ev, settings)
            if ev.passed:
                matched_evals.append((snap, ev, True))
        elif is_retail_ingest and ev.reason.startswith("above_target:"):
            # Record live retail price observation (non-alerting) so retailer_matrix stays current.
            vet_ev = await vet_deal_with_ai(
                raw,
                snap,
                EvaluationResult(
                    True,
                    ev.landed_cost_usd,
                    ev.deal_score,
                    ev.reason,
                    matched_bundle=ev.matched_bundle,
                    matched_bundle_names=ev.matched_bundle_names,
                    effective_target_usd=ev.effective_target_usd,
                ),
                settings,
            )
            if vet_ev.passed:
                matched_evals.append((snap, ev, False))

    now = utcnow()
    pending_alerts: List[tuple[int, int, str]] = []
    results: List[dict] = []
    deal_matches_count = 0
    observations_count = 0

    with get_session() as session:
        for snap, ev, deal_matched in matched_evals:
            existing = session.scalar(
                select(Listing).where(
                    Listing.watch_item_id == snap.id,
                    Listing.provider == raw.provider,
                    Listing.external_id == raw.external_id,
                )
            )
            if deal_matched:
                deal_matches_count += 1
                notify, notify_reason = should_notify(
                    existing, ev.landed_cost_usd, ev, settings, now=now
                )
                if notify and not getattr(raw, "is_verified", True):
                    notify = False
                    ev_reason = f"{ev.reason} [unverified snippet — alert suppressed]"
                else:
                    ev_reason = ev.reason
            else:
                observations_count += 1
                notify = False
                notify_reason = ev.reason
                ev_reason = ev.reason

            price_val = float(raw.price_usd or 0.0)
            ship_val = float(raw.shipping_usd or 0.0)
            if existing:
                existing.price_usd = price_val
                existing.shipping_usd = ship_val
                existing.landed_cost_usd = ev.landed_cost_usd
                existing.deal_score = ev.deal_score
                existing.deal_reason = ev_reason
                existing.last_seen_at = now
                if existing.state == "new" and not deal_matched:
                    existing.state = "ignored"
                target_listing = existing
            else:
                target_listing = Listing(
                    watch_item_id=snap.id,
                    provider=raw.provider,
                    external_id=raw.external_id,
                    url=raw.url,
                    title=raw.title,
                    description=raw.description[:2000],
                    price_usd=price_val,
                    shipping_usd=ship_val,
                    landed_cost_usd=ev.landed_cost_usd,
                    condition=raw.condition,
                    location_text=raw.location_text[:255],
                    distance_miles=raw.distance_miles,
                    image_url=raw.image_url,
                    matched_bundle=ev.matched_bundle,
                    matched_bundle_names=ev.matched_bundle_names,
                    deal_score=ev.deal_score,
                    deal_reason=ev_reason,
                    state="new" if deal_matched else "ignored",
                    first_seen_at=now,
                    last_seen_at=now,
                )
                session.add(target_listing)
                session.flush()
            if notify:
                pending_alerts.append((snap.id, target_listing.id, notify_reason))
            if price_val > 0 and raw.url:
                dom = urlparse(raw.url).netloc.lower().removeprefix("www.")
                if dom:
                    gap = session.scalar(
                        select(ProviderGap).where(
                            ProviderGap.domain == dom, ProviderGap.status == "open"
                        )
                    )
                    if gap:
                        gap.status = "resolved"
                        gap.last_seen_at = now
            results.append(
                {
                    "watch_item_id": snap.id,
                    "listing_id": target_listing.id,
                    "deal_score": ev.deal_score,
                    "deal_matched": deal_matched,
                    "will_notify": notify,
                    "reason": notify_reason,
                }
            )

    alerts_sent = 0
    for wid, lid, reason in pending_alerts:
        msg_id: Optional[int] = None
        if alert_cb is not None:
            try:
                msg_id = await alert_cb(wid, lid, reason)
            except Exception as exc:
                logger.warning("Ingest alert callback failed for listing %s: %s", lid, exc)
        with get_session() as session:
            lst = session.get(Listing, lid)
            if lst:
                lst.state = "notified"
                lst.last_notified_price_usd = lst.landed_cost_usd
                lst.snooze_until = None
                if msg_id is not None:
                    lst.telegram_message_id = msg_id
        alerts_sent += 1

    return {
        "matched_watches": deal_matches_count,
        "recorded_observations": observations_count,
        "alerts_sent": alerts_sent,
        "results": results,
    }


class SchedulerService:
    """Periodic background loop checking due (watch_item, provider) pairs."""

    def __init__(
        self,
        settings: Settings,
        alert_cb: Optional[AlertCallback] = None,
        run_research_loop: bool = True,
    ) -> None:
        self.settings = settings
        self.alert_cb = alert_cb
        self.run_research_loop = run_research_loop
        self._task: Optional[asyncio.Task] = None
        self._research_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._last_prune_at: Optional[datetime] = None

    def start(self) -> None:
        self._stop_event.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="argos-scheduler")
        if self.run_research_loop and (self._research_task is None or self._research_task.done()):
            self._research_task = asyncio.create_task(self._research_loop(), name="argos-research")

    async def stop(self) -> None:
        self._stop_event.set()
        for t in (self._task, self._research_task):
            if t is not None:
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass

    async def run_queued_research(self, limit: int = 3) -> List[int]:
        """Process WatchItems queued for background induction research."""
        from argos.inductor import process_queued_item_research

        with get_session() as session:
            queued_ids = list(
                session.scalars(
                    select(WatchItem.id)
                    .where(WatchItem.research_status == "queued")
                    .order_by(WatchItem.created_at.asc())
                    .limit(limit)
                ).all()
            )
        completed: List[int] = []
        for iid in queued_ids:
            if self._stop_event.is_set():
                break
            res_id = await process_queued_item_research(iid, self.settings, fetch_image=True)
            if res_id:
                completed.append(res_id)
                with get_session() as session:
                    item = session.get(WatchItem, res_id)
                    is_active = bool(item and item.status == "active")
                if is_active:
                    try:
                        await run_item_scan_now(res_id, self.settings, alert_cb=self.alert_cb)
                    except Exception as exc:
                        logger.warning("Initial scan after background research failed for %s: %s", res_id, exc)
        return completed

    async def _research_loop(self) -> None:
        load_all_providers()
        # Recover any watches left mid-research from an interrupted worker pod restart.
        with get_session() as session:
            stale_researching = session.scalars(
                select(WatchItem).where(WatchItem.research_status == "researching")
            ).all()
            for it in stale_researching:
                it.research_status = "queued"
                it.induction_summary = "Re-queued after worker restart; resuming market research..."
            if stale_researching:
                logger.info("Re-queued %d interrupted researching watch(es) on startup.", len(stale_researching))
        await asyncio.sleep(1.5)
        while not self._stop_event.is_set():
            try:
                await self.run_queued_research(limit=3)
            except Exception as exc:
                logger.exception("Research queue loop error: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=float(self.settings.research_poll_seconds)
                )
            except asyncio.TimeoutError:
                continue

    async def _loop(self) -> None:
        load_all_providers()
        logger.info("Argos scheduler started (tick=%ss)", self.settings.scheduler_tick_seconds)
        # Short initial delay to allow FastAPI & Telegram startup to settle.
        await asyncio.sleep(5)
        while not self._stop_event.is_set():
            try:
                await self.run_due_checks()
                now_prune = utcnow()
                if (
                    self.settings.invite_autoprune_days > 0
                    and (self._last_prune_at is None or (now_prune - self._last_prune_at) >= timedelta(hours=6))
                ):
                    from argos.auth import prune_inactive_invites

                    self._last_prune_at = now_prune
                    with get_session() as prune_session:
                        pruned = prune_inactive_invites(
                            prune_session, older_than_days=self.settings.invite_autoprune_days
                        )
                    if pruned:
                        logger.info("Auto-pruned %d inactive invite link(s).", pruned)
                    from argos.wishlist_edge import sync_all_public_wishlists

                    await sync_all_public_wishlists(self.settings)
            except Exception as exc:
                logger.exception("Scheduler tick error: %s", exc)
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=float(self.settings.scheduler_tick_seconds)
                )
            except asyncio.TimeoutError:
                continue

    async def run_due_checks(self) -> List[dict]:
        """Run all (watch_item, provider) checks whose interval has elapsed."""
        now = utcnow()
        due_pairs: List[tuple[int, str]] = []

        with get_session() as session:
            items = session.scalars(select(WatchItem).where(WatchItem.status == "active")).all()
            for item in items:
                if getattr(item, "research_status", "ready") != "ready":
                    continue
                states = {
                    rs.provider: rs
                    for rs in session.scalars(
                        select(ProviderRunState).where(ProviderRunState.watch_item_id == item.id)
                    ).all()
                }
                for pname in item.active_providers or []:
                    if pname == "stock_page" and not (getattr(item, "watch_url", "") or "").strip():
                        continue
                    prov = get_provider(pname)
                    if prov is None or not prov.is_configured(self.settings):
                        continue
                    interval = effective_interval_minutes(prov, item.is_hot)
                    if is_due(states.get(pname), interval, now=now):
                        due_pairs.append((item.id, pname))

        if self.settings.enable_queue_dispatch:
            with get_session() as session:
                reclaimed = reclaim_stale_jobs(session, stale_minutes=15)
                if reclaimed:
                    logger.warning("Reclaimed %d stale job(s) from JobQueue.", reclaimed)
                for item_id, pname in due_pairs:
                    enqueue_job(
                        session,
                        queue=queue_for_provider(pname),
                        job_type="scan_provider",
                        watch_item_id=item_id,
                        provider=pname,
                        priority=5,
                    )
            return [{"queued": True, "watch_item_id": iid, "provider": p} for iid, p in due_pairs]

        outcomes: List[dict] = []
        for item_id, pname in due_pairs:
            if self._stop_event.is_set():
                break
            res = await run_provider_for_item(item_id, pname, self.settings, alert_cb=self.alert_cb)
            outcomes.append(res)
        return outcomes


class QueueWorkerService:
    """Dedicated worker loop consuming jobs from Postgres-backed JobQueue."""

    def __init__(
        self,
        settings: Settings,
        queues: List[str],
        alert_cb: Optional[AlertCallback] = None,
        role_name: str = "worker",
    ) -> None:
        self.settings = settings
        self.queues = list(queues)
        self.alert_cb = alert_cb
        self.worker_id = default_worker_id(role_name)
        self._task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        self._stop_event.clear()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name=f"argos-q-{','.join(self.queues)}")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def process_one(self) -> bool:
        """Claim and execute at most one job for this worker's queues."""
        with get_session() as session:
            job = claim_next_job(session, self.queues, self.worker_id)
            if job is None:
                return False
            job_id = job.id
            job_type = job.job_type
            watch_item_id = job.watch_item_id
            provider = job.provider
            payload = dict(job.payload or {})

        try:
            if job_type == "scan_provider" and watch_item_id and provider:
                await run_provider_for_item(
                    watch_item_id, provider, self.settings, alert_cb=self.alert_cb
                )
            elif job_type == "induct_item" and watch_item_id:
                from argos.inductor import process_queued_item_research

                res_id = await process_queued_item_research(
                    watch_item_id, self.settings, fetch_image=True
                )
                if res_id:
                    with get_session() as session:
                        it = session.get(WatchItem, res_id)
                        if it and it.status == "active":
                            for pname in it.active_providers or []:
                                enqueue_job(
                                    session,
                                    queue=queue_for_provider(pname),
                                    job_type="scan_provider",
                                    watch_item_id=res_id,
                                    provider=pname,
                                    priority=3,
                                )
            elif job_type == "reinduct_item" and watch_item_id:
                from argos.inductor import reinduct_item

                await reinduct_item(
                    watch_item_id,
                    self.settings,
                    fetch_image=bool(payload.get("fetch_image", False)),
                )
            with get_session() as session:
                complete_job(session, job_id)
        except Exception as exc:
            logger.exception("Queue job %s (%s) failed: %s", job_id, job_type, exc)
            with get_session() as session:
                fail_job(session, job_id, str(exc))
        return True

    async def _loop(self) -> None:
        load_all_providers()
        logger.info("QueueWorkerService started (queues=%s, id=%s)", self.queues, self.worker_id)
        while not self._stop_event.is_set():
            did_work = False
            try:
                did_work = await self.process_one()
            except Exception as exc:
                logger.exception("QueueWorkerService loop error: %s", exc)
            if did_work:
                await asyncio.sleep(0.05)
                continue
            try:
                await asyncio.wait_for(
                    self._stop_event.wait(), timeout=float(self.settings.worker_poll_seconds)
                )
            except asyncio.TimeoutError:
                continue

def build_close_to_target_digest(
    session: Session,
    stale_days: int = 30,
    max_gap_pct: float = 0.15,
) -> List[dict]:
    """Find active watches with no recent alerts whose observed street prices are within max_gap_pct of target."""
    now = utcnow()
    cutoff = now - timedelta(days=stale_days)
    items = session.scalars(select(WatchItem).where(WatchItem.status == "active")).all()
    digest: List[dict] = []
    for item in items:
        target = item.new_deal_target_usd or item.used_deal_target_usd
        if not target or target <= 0:
            continue
        recent_alert = session.scalar(
            select(Listing)
            .where(
                Listing.watch_item_id == item.id,
                Listing.state.in_(("notified", "bought")),
                Listing.last_seen_at >= cutoff,
            )
            .limit(1)
        )
        if recent_alert is not None:
            continue
        prices: List[float] = []
        for bm in session.scalars(select(PriceBenchmark).where(PriceBenchmark.watch_item_id == item.id)).all():
            if bm.price_usd and bm.price_usd > 0:
                prices.append(float(bm.price_usd + (bm.shipping_usd or 0.0)))
        for lst in session.scalars(select(Listing).where(Listing.watch_item_id == item.id)).all():
            if lst.landed_cost_usd and lst.landed_cost_usd > 0:
                prices.append(float(lst.landed_cost_usd))
        if not prices:
            continue
        best = min(prices)
        if target < best <= target * (1.0 + max_gap_pct):
            gap_pct = round(((best - target) / target) * 100.0, 1)
            digest.append(
                {
                    "watch_item_id": item.id,
                    "name": item.name,
                    "target_usd": round(target, 2),
                    "best_observed_usd": round(best, 2),
                    "gap_pct": gap_pct,
                }
            )
    return digest

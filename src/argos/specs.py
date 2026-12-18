"""Structured product specification schema, spec caching, and unified listing viability."""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.orm import Session

from argos.models import Listing, SpecCache, WatchItem, utcnow

SUPPRESSED_LISTING_STATES = frozenset(
    {
        "quiesced_price",
        "quiesced_wrong_item",
        "quiesced_distance",
        "quiesced_expired",
        "quiesced_false_positive",
        "quiesced_outcompeted",
        "bought",
    }
)

HARD_REJECT_REASON_PREFIXES = (
    "missing_price",
    "placeholder_or_scam_price",
    "missing_title",
    "universal_negative:",
    "negative_keyword:",
    "missing_required_token",
    "outside_radius",
    "ai_rejected:",
    "below_sane_price_floor:",
    "wrong_capacity",
    "wrong_kit_geometry",
    "non_genuine_or_clone",
    "non_genuine_for_brand:",
    "non_genuine_style:",
    "accessory_or_part:",
    "server_or_ecc_memory:",
    "missing_compound_model:",
    "media_or_game_not_hardware:",
    "wrong_platform:",
    "condition_below_floor:",
)

SPEC_CACHE_TTL_DAYS = 30


def _clean_str_list(val: Any, limit: int = 24) -> List[str]:
    if not isinstance(val, list):
        return []
    out: List[str] = []
    seen: set[str] = set()
    for item in val:
        s = str(item or "").strip()
        if not s:
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s[:80])
        if len(out) >= limit:
            break
    return out


def normalize_structured_spec(
    raw: Any,
    *,
    name: str = "",
    category: str = "general",
    negative_keywords: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Normalize a structured WatchSpec dict with safe defaults."""
    src = raw if isinstance(raw, dict) else {}
    condition_floor = str(src.get("condition_floor") or "any").strip().lower()
    if condition_floor not in ("any", "new", "used_good"):
        condition_floor = "any"

    excludes = _clean_str_list(src.get("excludes"))
    if not excludes and negative_keywords:
        excludes = _clean_str_list(negative_keywords, limit=12)

    return {
        "brand": str(src.get("brand") or "").strip()[:80],
        "core_noun": str(src.get("core_noun") or name or "").strip()[:100],
        "model_numbers": _clean_str_list(src.get("model_numbers"), limit=10),
        "must_be_genuine": bool(src.get("must_be_genuine", False)),
        "kit_geometry": str(src.get("kit_geometry") or "").strip()[:80],
        "platform_fitment": str(src.get("platform_fitment") or category or "").strip()[:80],
        "condition_floor": condition_floor,
        "excludes": excludes,
        "baseline_source": str(src.get("baseline_source") or "").strip()[:160],
    }


def normalize_query_for_cache(raw_request: str) -> str:
    """Canonicalize a raw watch request for SpecCache lookup."""
    text = re.sub(r"\s+", " ", (raw_request or "").strip().lower())
    return text[:255]


def build_spec_cache_key(raw_request: str) -> str:
    """Return a stable SHA-256 hex key for a normalized watch request."""
    norm = normalize_query_for_cache(raw_request)
    return hashlib.sha256(norm.encode("utf-8")).hexdigest()[:64]


def lookup_spec_cache(session: Session, raw_request: str) -> Optional[SpecCache]:
    """Return a fresh SpecCache row for raw_request if present and within TTL."""
    key = build_spec_cache_key(raw_request)
    row = session.scalar(select(SpecCache).where(SpecCache.cache_key == key))
    if row is None:
        return None
    cutoff = utcnow() - timedelta(days=SPEC_CACHE_TTL_DAYS)
    if row.updated_at and row.updated_at < cutoff:
        return None
    row.hit_count = int(row.hit_count or 0) + 1
    return row


def save_spec_cache(
    session: Session,
    item: WatchItem,
) -> SpecCache:
    """Upsert SpecCache from a freshly inducted WatchItem."""
    norm = normalize_query_for_cache(item.raw_request)
    key = build_spec_cache_key(item.raw_request)
    existing = session.scalar(select(SpecCache).where(SpecCache.cache_key == key))
    spec = normalize_structured_spec(
        item.structured_spec,
        name=item.name,
        category=item.category,
        negative_keywords=item.negative_keywords,
    )
    if existing:
        existing.normalized_query = norm
        existing.category = item.category or "general"
        existing.structured_spec = spec
        existing.retail_baseline_usd = item.retail_baseline_usd
        existing.trusted_retailers = list(item.trusted_retailers or [])
        existing.active_providers = list(item.active_providers or [])
        existing.updated_at = utcnow()
        return existing

    row = SpecCache(
        cache_key=key,
        normalized_query=norm,
        category=item.category or "general",
        structured_spec=spec,
        retail_baseline_usd=item.retail_baseline_usd,
        trusted_retailers=list(item.trusted_retailers or []),
        active_providers=list(item.active_providers or []),
        hit_count=1,
    )
    session.add(row)
    return row


def compute_listing_viability(listing: Listing, now_dt=None) -> bool:
    """Single source of truth for whether a Listing is viable for UI/alerts."""
    if listing.state in SUPPRESSED_LISTING_STATES:
        return False
    if listing.state == "quiesced_timing":
        cur_now = now_dt or utcnow()
        if listing.snooze_until is None or listing.snooze_until > cur_now:
            return False
    if listing.verification_status == "dead":
        return False
    reason = (listing.deal_reason or "").strip()
    if listing.state == "ignored":
        return False
    if any(reason.startswith(prefix) for prefix in HARD_REJECT_REASON_PREFIXES):
        return False
    return True


def sync_listing_viability(listing: Listing, now_dt=None) -> bool:
    """Recompute and persist listing.is_viable from current state/reason/verification."""
    viable = compute_listing_viability(listing, now_dt=now_dt)
    listing.is_viable = viable
    return viable

"""Multi-channel notification dispatchers (Pushover + Telegram) for Argos deal alerts."""

import logging
from typing import Awaitable, Callable, Optional, Tuple

import httpx

from argos.config import Settings
from argos.db import get_session
from argos.models import Listing, User, WatchItem

logger = logging.getLogger(__name__)

PUSHOVER_API_URL = "https://api.pushover.net/1/messages.json"
TELEGRAM_API_BASE = "https://api.telegram.org"

AlertCallback = Callable[[int, int, str], Awaitable[Optional[int]]]


def resolve_pushover_token(user: Optional[User], settings: Settings) -> str:
    """Resolve the Pushover application token (user override first, then server setting)."""
    user_tok = (getattr(user, "pushover_api_token", "") or "").strip() if user else ""
    if user_tok:
        return user_tok
    return (settings.pushover_app_token or "").strip()


def format_pushover_alert(item: WatchItem, listing: Listing, alert_reason: str) -> Tuple[str, str]:
    """Format a plain-text Pushover title and body for a matched deal listing."""
    if alert_reason == "back_in_stock" or getattr(item, "watch_mode", "deal") == "in_stock":
        prefix = "Back in Stock"
    elif alert_reason == "price_drop":
        prefix = "Price Drop"
    else:
        prefix = "New Deal"
    title = f"{prefix}: {item.name}"[:250]

    ship_note = f" (+${listing.shipping_usd:,.2f} ship)" if listing.shipping_usd > 0 else ""
    pct_str = ""
    if item.retail_baseline_usd and item.retail_baseline_usd > 0:
        pct = ((item.retail_baseline_usd - listing.landed_cost_usd) / item.retail_baseline_usd) * 100.0
        if pct > 0:
            pct_str = f" ({pct:.0f}% below retail)"

    lines = [
        listing.title,
        f"Landed: ${listing.landed_cost_usd:,.2f}{ship_note}{pct_str}",
        f"Source: {listing.provider} | Cond: {listing.condition} | Score: {listing.deal_score:.0f}/100",
    ]
    loc_bits = []
    if listing.location_text:
        loc_bits.append(listing.location_text)
    if listing.distance_miles is not None:
        loc_bits.append(f"{listing.distance_miles:.1f} mi away")
    if loc_bits:
        lines.append("Location: " + " | ".join(loc_bits))
    if listing.deal_reason:
        lines.append(listing.deal_reason)
    return title, "\n".join(lines)[:1024]


async def send_pushover_message(
    user_key: str,
    app_token: str,
    title: str,
    message: str,
    url: str = "",
    url_title: str = "",
    device: str = "",
) -> dict:
    """Send a notification via the Pushover Messages API."""
    clean_user = (user_key or "").strip()
    clean_token = (app_token or "").strip()
    if not clean_user or not clean_token:
        raise ValueError("Pushover user key and application token are required")

    payload = {
        "token": clean_token,
        "user": clean_user,
        "title": title[:250],
        "message": message[:1024],
    }
    if url:
        payload["url"] = url[:512]
        if url_title:
            payload["url_title"] = url_title[:100]
    if (device or "").strip():
        payload["device"] = device.strip()[:64]

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(PUSHOVER_API_URL, data=payload)
        if resp.status_code >= 400:
            detail = resp.text[:240]
            try:
                errs = resp.json().get("errors")
                if errs:
                    detail = "; ".join(str(e) for e in errs)
            except Exception:
                pass
            raise RuntimeError(f"Pushover error ({resp.status_code}): {detail}")
        return resp.json()


async def send_telegram_text(bot_token: str, chat_id: int, text: str) -> dict:
    """Send a direct message via Telegram Bot HTTP API (works from web or worker process)."""
    clean_token = (bot_token or "").strip()
    if not clean_token:
        raise ValueError("Telegram bot token is not configured on the server")
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{TELEGRAM_API_BASE}/bot{clean_token}/sendMessage",
            json={
                "chat_id": int(chat_id),
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )
        if resp.status_code >= 400:
            detail = resp.text[:240]
            try:
                desc = resp.json().get("description")
                if desc:
                    detail = str(desc)
            except Exception:
                pass
            raise RuntimeError(f"Telegram error ({resp.status_code}): {detail}")
        return resp.json()


async def send_pushover_deal_alert(
    watch_item_id: int, listing_id: int, alert_reason: str, settings: Settings
) -> bool:
    """Dispatch a Pushover alert if the watch owner has Pushover credentials configured."""
    if not settings.enable_pushover:
        return False
    with get_session() as session:
        item = session.get(WatchItem, watch_item_id)
        listing = session.get(Listing, listing_id)
        if not item or not listing or not item.owner:
            return False
        user_key = (getattr(item.owner, "pushover_user_key", "") or "").strip()
        app_token = resolve_pushover_token(item.owner, settings)
        device = (getattr(item.owner, "pushover_device", "") or "").strip()
        if not user_key or not app_token:
            return False
        title, body = format_pushover_alert(item, listing, alert_reason)
        listing_url = listing.url or ""

    await send_pushover_message(
        user_key=user_key,
        app_token=app_token,
        title=title,
        message=body,
        url=listing_url,
        url_title="Open Listing" if listing_url else "",
        device=device,
    )
    return True


def build_alert_dispatcher(settings: Settings, bot=None) -> AlertCallback:
    """Build a unified callback dispatching deal alerts to Telegram and Pushover."""

    async def _dispatch(watch_item_id: int, listing_id: int, alert_reason: str) -> Optional[int]:
        tg_msg_id: Optional[int] = None
        if bot is not None and getattr(bot, "is_enabled", False):
            try:
                tg_msg_id = await bot.send_deal_alert(watch_item_id, listing_id, alert_reason)
            except Exception as exc:
                logger.warning("Telegram deal dispatch failed for listing %s: %s", listing_id, exc)
        if settings.enable_pushover:
            try:
                await send_pushover_deal_alert(watch_item_id, listing_id, alert_reason, settings)
            except Exception as exc:
                logger.warning("Pushover deal dispatch failed for listing %s: %s", listing_id, exc)
        return tg_msg_id

    return _dispatch

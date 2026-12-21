"""FastAPI REST API, SSE stream, auth/invite/wishlist routes, and SPA host for Argos v2."""

import asyncio
import json
import logging
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlparse

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from argos import __version__
from argos.ai_settings import (
    ResolvedAiEndpoint,
    load_ai_endpoints_config,
    resolve_ai_format,
    sanitize_ai_endpoints_config,
    save_ai_endpoints_config,
)
from argos.ollama_client import test_ai_endpoint
from argos.auth import (
    SESSION_COOKIE_NAME,
    VALID_WISHLIST_VISIBILITIES,
    can_viewer_see_wishlist_item,
    consume_recovery_code,
    count_remaining_recovery_codes,
    create_invite_link,
    create_password_reset_token,
    find_valid_invite,
    find_valid_reset_token,
    get_session_secret,
    issue_recovery_codes,
    invite_status_label,
    list_cf_access_allow_emails,
    protected_admin_emails,
    prune_inactive_invites,
    remove_cf_access_allow_email,
    resolve_or_provision_cf_user,
    serialize_anonymous_claim_for_viewer,
    set_item_share_viewer_ids,
    set_owner_circle_viewer_ids,
    revoke_worker_invite,
    sign_session_cookie,
    sign_worker_invite_token,
    sync_cf_access_allow_email,
    verify_cf_access_jwt,
    verify_session_cookie,
)
from argos.companion import (
    build_dashboard_payload,
    build_hermes_status_payload,
    build_wishlist_payload,
)
from argos.config import Settings, get_settings
from argos.db import (
    check_db_health,
    ensure_default_admin,
    get_session,
    hash_password,
    init_db,
    verify_password,
)
from argos.geo import geocode_postal, lookup_postal_place, suggest_market_slug
from argos.image_fetcher import fallback_svg_for_category, fetch_product_image
from argos.inductor import enqueue_item_research, induct_item, reinduct_item, upsert_provider_gap
from argos.models import (
    ApiUsageLog,
    GiftList,
    GiftListCollaborator,
    HermesActivity,
    InviteLink,
    PasswordResetToken,
    Listing,
    PriceBenchmark,
    ProviderGap,
    User,
    WatchItem,
    WatchItemGiftList,
    WishlistClaim,
    utcnow,
)
from argos.providers.base import RawListing
from argos.providers.link_resolver import domain_of
from argos.providers.registry import list_providers, load_all_providers
from argos.specificity import validate_watch_specificity
from argos.scheduler import (
    SchedulerService,
    apply_listing_feedback,
    build_close_to_target_digest,
    ingest_external_listing,
    run_item_scan_now,
)
from argos.notifier import build_alert_dispatcher, resolve_pushover_token, send_pushover_message, send_telegram_text
from argos.telegram_bot import ArgosTelegramBot
from argos.validator import run_full_validation
from argos.wishlist_edge import (
    delete_public_wishlist_snapshot,
    fetch_edge_claims,
    sync_gift_list_snapshot,
    sync_public_wishlist_for_user,
)

logger = logging.getLogger(__name__)

_BASE_DIR = Path(__file__).resolve().parent
_TEMPLATES_DIR = _BASE_DIR / "templates"
_STATIC_DIR = _BASE_DIR / "static"
_DIST_DIR = _STATIC_DIR / "dist"


class UserCreateRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    display_name: str = Field(..., min_length=1, max_length=120)
    email: Optional[str] = None
    password: str = ""
    home_postal: str = "76227"
    craigslist_site: str = "dallas"
    facebook_city_slug: str = "dallas"
    telegram_chat_id: Optional[int] = None
    is_admin: bool = False


class UserPatchRequest(BaseModel):
    display_name: Optional[str] = None
    email: Optional[str] = None
    password: Optional[str] = None
    home_postal: Optional[str] = None
    home_city: Optional[str] = None
    home_lat: Optional[float] = None
    home_lon: Optional[float] = None
    craigslist_site: Optional[str] = None
    facebook_city_slug: Optional[str] = None
    telegram_chat_id: Optional[int] = None
    pushover_user_key: Optional[str] = None
    pushover_api_token: Optional[str] = None
    pushover_device: Optional[str] = None
    default_wishlist_visibility: Optional[str] = None
    locale_configured: Optional[bool] = None


class AllowEmailRequest(BaseModel):
    email: str = Field(..., min_length=3, max_length=255)


class TestNotificationRequest(BaseModel):
    channel: str = Field(..., pattern="^(pushover|telegram)$")


class LoginRequest(BaseModel):
    username: Optional[str] = None
    password: str = ""
    api_token: Optional[str] = None


class RecoverPasswordRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    recovery_code: str = Field(..., min_length=6, max_length=32)
    new_password: str = Field(..., min_length=8, max_length=256)


class InviteCreateRequest(BaseModel):
    label: str = Field(default="", max_length=120)
    invited_email: str = Field(default="", max_length=255)
    max_uses: int = Field(default=1, ge=1, le=50)
    expires_hours: Optional[int] = Field(default=168, ge=1, le=8760)
    role_is_admin: bool = False


class InviteAcceptRequest(BaseModel):
    username: str = Field(..., min_length=2, max_length=64)
    display_name: str = Field(..., min_length=1, max_length=120)
    password: str = Field(default="", max_length=256)
    home_postal: str = ""
    home_city: str = ""
    craigslist_site: str = ""
    facebook_city_slug: str = ""


class ResetConfirmRequest(BaseModel):
    new_password: str = Field(..., min_length=8, max_length=256)
    regenerate_recovery_codes: bool = False


class InductRequest(BaseModel):
    raw_request: str = Field(..., min_length=2)
    is_hot: bool = False
    auto_activate: bool = False
    notify_telegram: bool = True
    fetch_image: bool = True
    async_research: bool = False
    radius_miles: Optional[int] = Field(default=None, ge=5, le=250)
    watch_mode: str = "deal"
    watch_url: str = ""
    max_price_usd: Optional[float] = Field(default=None, gt=0)
    custom_name: str = ""
    image_url: str = ""
    is_wishlisted: bool = False
    wishlist_visibility: str = "private"
    wishlist_notes: str = ""
    pinned_url: str = ""
    gift_list_ids: List[int] = Field(default_factory=list)
    variant_specs: Dict[str, Any] = Field(default_factory=dict)
    north_america_only: bool = True
    max_active_deals: int = Field(default=5, ge=0, le=50)
    shared_viewer_ids: List[int] = Field(default_factory=list)
    override_payload: Optional[Dict[str, Any]] = None


class ExtensionClipRequest(BaseModel):
    url: str = Field(..., min_length=4)
    title: str = Field(default="", max_length=255)
    price_usd: Optional[float] = Field(default=None, gt=0)
    image_url: str = ""
    watch_mode: str = "deal"
    is_hot: bool = False
    is_wishlisted: bool = False
    wishlist_visibility: str = "private"
    wishlist_notes: str = ""
    shared_viewer_ids: List[int] = Field(default_factory=list)


class BatchInductRequest(BaseModel):
    items: List[InductRequest] = Field(..., min_length=1, max_length=50)
    skip_duplicates: bool = True


class RefreshImageRequest(BaseModel):
    image_url: Optional[str] = None
    alternative: bool = False
    exclude_urls: List[str] = Field(default_factory=list)


class WatchPatchRequest(BaseModel):
    name: Optional[str] = None
    is_hot: Optional[bool] = None
    status: Optional[str] = None
    watch_mode: Optional[str] = None
    watch_url: Optional[str] = None
    radius_miles: Optional[int] = None
    retail_baseline_usd: Optional[float] = None
    new_deal_target_usd: Optional[float] = None
    used_deal_target_usd: Optional[float] = None
    search_queries: Optional[List[str]] = None
    required_tokens: Optional[List[Any]] = None
    negative_keywords: Optional[List[str]] = None
    trusted_retailers: Optional[List[Dict[str, Any]]] = None
    deal_likelihood: Optional[str] = None
    active_providers: Optional[List[str]] = None
    is_wishlisted: Optional[bool] = None
    wishlist_visibility: Optional[str] = None
    wishlist_notes: Optional[str] = None
    gift_list_id: Optional[int] = None
    gift_list_ids: Optional[List[int]] = None
    pinned_url: Optional[str] = None
    variant_specs: Optional[Dict[str, Any]] = None
    structured_spec: Optional[Dict[str, Any]] = None
    north_america_only: Optional[bool] = None
    max_active_deals: Optional[int] = Field(default=None, ge=0, le=50)
    shared_viewer_ids: Optional[List[int]] = None


class WishlistCircleRequest(BaseModel):
    default_wishlist_visibility: str = "private"
    viewer_ids: List[int] = Field(default_factory=list)


class PublicWishlistShareRequest(BaseModel):
    enabled: bool = True
    rotate: bool = False
    allow_claim: Optional[bool] = None


class GiftListCreateRequest(BaseModel):
    name: str
    recipient_name: str
    allow_claim: bool = True
    is_unified: bool = False


class GiftListPatchRequest(BaseModel):
    name: Optional[str] = None
    recipient_name: Optional[str] = None
    allow_claim: Optional[bool] = None
    is_unified: Optional[bool] = None
    collaborator_user_ids: Optional[List[int]] = None
    regenerate_token: bool = False


class WishlistClaimRequest(BaseModel):
    note: str = Field(default="", max_length=300)


class BenchmarkRequest(BaseModel):
    source: str = Field(..., min_length=1)
    price_usd: float = Field(..., gt=0)
    market_type: str = "new"
    url: str = ""
    title: str = ""


class HermesActivityRequest(BaseModel):
    operation: str = Field(..., min_length=1)
    status: str = "running"
    detail: str = ""
    target_domain: str = ""
    watch_item_id: Optional[int] = None
    activity_id: Optional[int] = None
    duration_seconds: Optional[float] = None


class ProviderGapPatchRequest(BaseModel):
    status: str = Field(..., min_length=2)
    reason: Optional[str] = None


class FeedbackRequest(BaseModel):
    action: str
    notes: str = ""


class RetailerFeedbackRequest(BaseModel):
    domain: str = Field(..., min_length=2)
    action: str = Field(..., min_length=2)
    notes: str = ""


class IngestRequest(BaseModel):
    title: str = Field(..., min_length=2)
    price_usd: float = Field(..., gt=0)
    shipping_usd: float = 0.0
    url: str = Field(..., min_length=4)
    source: str = "facebook_saved_search"
    condition: str = "used"
    market_type: str = "secondhand"
    location_text: str = ""
    distance_miles: Optional[float] = None
    description: str = ""
    image_url: str = ""
    external_id: str = ""
    watch_item_id: Optional[int] = None


def _serialize_item(item: WatchItem, include_details: bool = False) -> dict:
    """Serialize WatchItem for its owner/API — NEVER includes WishlistClaim fields."""
    ts = int(item.updated_at.timestamp()) if item.updated_at else 0
    data = {
        "id": item.id,
        "user_id": item.user_id,
        "name": item.name,
        "raw_request": item.raw_request,
        "category": item.category,
        "search_queries": item.search_queries,
        "required_tokens": item.required_tokens,
        "negative_keywords": item.negative_keywords,
        "bundle_components": item.bundle_components,
        "retail_baseline_usd": item.retail_baseline_usd,
        "new_deal_target_usd": item.new_deal_target_usd,
        "used_deal_target_usd": item.used_deal_target_usd,
        "deal_likelihood": item.deal_likelihood,
        "trusted_retailers": item.trusted_retailers,
        "active_providers": item.active_providers,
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
            {m.gift_list_id for m in (getattr(item, "gift_list_memberships", None) or [])}
            | ({item.gift_list_id} if getattr(item, "gift_list_id", None) else set())
        ),
        "pinned_url": getattr(item, "pinned_url", ""),
        "variant_specs": dict(getattr(item, "variant_specs", None) or {}),
        "structured_spec": dict(getattr(item, "structured_spec", None) or {}),
        "north_america_only": bool(getattr(item, "north_america_only", True)),
        "max_active_deals": int(getattr(item, "max_active_deals", 5) or 0),
        "shared_viewer_ids": sorted(
            s.viewer_user_id for s in (getattr(item, "item_shares", None) or [])
        ),
        "induction_summary": item.induction_summary,
        "image_url": item.image_url,
        "has_image": bool(item.image_data or item.image_url),
        "image_endpoint": f"/api/items/{item.id}/image?v={ts}",
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }
    if include_details:
        data["benchmarks"] = [
            {
                "id": b.id,
                "source": b.source,
                "market_type": b.market_type,
                "price_usd": b.price_usd,
                "url": b.url,
                "title": b.title,
            }
            for b in item.benchmarks
        ]
        data["run_states"] = [
            {
                "provider": rs.provider,
                "last_run_at": rs.last_run_at.isoformat() if rs.last_run_at else None,
                "last_status": rs.last_status,
                "last_error": rs.last_error,
                "items_found": rs.items_found,
                "new_alerts": rs.new_alerts,
            }
            for rs in item.run_states
        ]
    return data


def _serialize_listing(l: Listing) -> dict:
    return {
        "id": l.id,
        "watch_item_id": l.watch_item_id,
        "provider": l.provider,
        "external_id": l.external_id,
        "url": l.url,
        "title": l.title,
        "price_usd": l.price_usd,
        "shipping_usd": l.shipping_usd,
        "landed_cost_usd": l.landed_cost_usd,
        "condition": l.condition,
        "location_text": l.location_text,
        "distance_miles": l.distance_miles,
        "matched_bundle": l.matched_bundle,
        "matched_bundle_names": l.matched_bundle_names,
        "deal_score": l.deal_score,
        "deal_reason": l.deal_reason,
        "state": l.state,
        "last_notified_price_usd": l.last_notified_price_usd,
        "first_seen_at": l.first_seen_at.isoformat() if l.first_seen_at else None,
        "last_seen_at": l.last_seen_at.isoformat() if l.last_seen_at else None,
    }


def _is_https_request(request: Request, cfg: Settings) -> bool:
    if cfg.argos_cookie_secure is not None:
        return bool(cfg.argos_cookie_secure)
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _base_origin(request: Request, cfg: Settings) -> str:
    if cfg.argos_public_url:
        return cfg.argos_public_url.rstrip("/")
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "http").split(",")[0].strip()
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "localhost:8080"
    return f"{proto}://{host}".rstrip("/")


def _is_public_api_path(path: str, method: str) -> bool:
    if path in (
        "/api/health",
        "/api/auth/login",
        "/api/auth/logout",
        "/api/auth/me",
        "/api/auth/recover",
    ):
        return True
    if path.startswith("/api/invites/") and (method == "GET" or path.endswith("/accept")):
        return True
    if path.startswith("/api/password-reset/") or path == "/api/geo/lookup":
        return True
    return False


def create_app(
    settings: Optional[Settings] = None,
    enable_background: bool = True,
) -> FastAPI:
    """Create and configure the Argos FastAPI application."""
    cfg = settings or get_settings()
    bot = ArgosTelegramBot(cfg)
    scheduler = SchedulerService(
        cfg, alert_cb=build_alert_dispatcher(cfg, bot=bot)
    )
    templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        load_all_providers()
        init_db(cfg.database_url)
        if enable_background:
            if cfg.enable_telegram and bot.is_enabled:
                await bot.start()
            if cfg.enable_scheduler:
                scheduler.start()
        try:
            yield
        finally:
            if enable_background:
                await scheduler.stop()
                await bot.stop()

    app = FastAPI(title="Argos Deal Intelligence", version=__version__, lifespan=lifespan)

    def _public_share_info(u: User) -> dict:
        token = (getattr(u, "public_wishlist_token", "") or "").strip()
        worker_url = (cfg.cf_wishlist_worker_url or "").strip().rstrip("/")
        secret = (cfg.cf_wishlist_push_secret or "").strip()
        return {
            "enabled": bool(token),
            "share_token": token,
            "share_url": f"{worker_url}/?s={token}" if (token and worker_url) else "",
            "allow_claim": bool(getattr(u, "public_wishlist_allow_claim", True)),
            "worker_configured": bool(worker_url and secret),
        }

    async def _safe_sync_public_wishlist(owner_id: Optional[int]) -> None:
        if owner_id is None:
            return
        try:
            await sync_public_wishlist_for_user(owner_id, cfg)
        except Exception as exc:
            logger.warning("Public wishlist edge sync failed for user %s: %s", owner_id, exc)

    async def _safe_sync_gift_list(gift_list_id: Optional[int]) -> None:
        if gift_list_id is None:
            return
        try:
            await sync_gift_list_snapshot(gift_list_id, cfg)
        except Exception as exc:
            logger.warning("Gift list edge sync failed for list %s: %s", gift_list_id, exc)

    def _serialize_user(u: User, include_token: bool = False) -> dict:
        out = {
            "id": u.id,
            "username": u.username,
            "email": getattr(u, "email", None),
            "display_name": u.display_name,
            "is_admin": u.is_admin,
            "home_postal": u.home_postal,
            "home_city": getattr(u, "home_city", ""),
            "home_lat": u.home_lat,
            "home_lon": u.home_lon,
            "craigslist_site": u.craigslist_site,
            "facebook_city_slug": u.facebook_city_slug,
            "locale_configured": bool(getattr(u, "locale_configured", True)),
            "telegram_chat_id": u.telegram_chat_id,
            "pushover_user_key": getattr(u, "pushover_user_key", ""),
            "pushover_device": getattr(u, "pushover_device", ""),
            "has_pushover_api_token": bool(getattr(u, "pushover_api_token", "")),
            "default_wishlist_visibility": getattr(u, "default_wishlist_visibility", "private"),
            "created_at": u.created_at.isoformat() if u.created_at else None,
        }
        if include_token:
            out["api_token"] = u.api_token
        return out

    def _set_session_cookie(resp: Response, request: Request, user_id: int, session) -> None:
        secret = get_session_secret(session, cfg)
        signed = sign_session_cookie(user_id, secret, max_age_days=cfg.argos_session_days)
        resp.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=signed,
            httponly=True,
            samesite="lax",
            secure=_is_https_request(request, cfg),
            max_age=cfg.argos_session_days * 86400,
            path="/",
        )

    def _verified_cf_email(request: Request) -> Optional[str]:
        jwt_token = (
            request.headers.get("cf-access-jwt-assertion")
            or request.cookies.get("CF_Authorization")
            or ""
        ).strip()
        if not jwt_token:
            return None
        return verify_cf_access_jwt(jwt_token, cfg)

    def _resolve_caller(request: Request, session) -> tuple[Optional[User], bool, str]:
        """Resolve caller via Bearer/X-Api-Key, Cloudflare Access JWT, session cookie, or local default."""
        auth = request.headers.get("authorization") or ""
        bearer = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
        header_key = (request.headers.get("x-api-key") or "").strip()
        candidate = bearer or header_key
        if candidate:
            if cfg.argos_api_key and secrets.compare_digest(candidate, cfg.argos_api_key):
                return ensure_default_admin(session), True, "api_key"
            u = session.scalar(select(User).where(User.api_token == candidate))
            if u:
                return u, True, "token"
            return None, False, "invalid_token"

        cf_email = _verified_cf_email(request)
        if cf_email:
            path = request.url.path
            # Avoid auto-provisioning a placeholder user on invite onboarding routes
            if path.startswith(("/invite/", "/api/invites/")):
                existing_cf = session.scalar(
                    select(User).where(func.lower(User.email) == cf_email)
                )
                if existing_cf:
                    return existing_cf, True, "cf_access"
            else:
                cf_user = resolve_or_provision_cf_user(session, cf_email, cfg)
                if cf_user:
                    return cf_user, True, "cf_access"

        cookie_val = request.cookies.get(SESSION_COOKIE_NAME)
        if cookie_val:
            secret = get_session_secret(session, cfg)
            uid = verify_session_cookie(cookie_val, secret)
            if uid is not None:
                u = session.get(User, uid)
                if u:
                    return u, True, "cookie"

        if cfg.argos_require_auth:
            return None, False, "unauthenticated"

        if cfg.argos_api_key:
            return None, False, "api_key_required"

        return ensure_default_admin(session), True, "default_local"

    def _require_caller(request: Request, session) -> User:
        uid = getattr(request.state, "user_id", None)
        if uid is not None:
            u = session.get(User, uid)
            if u:
                return u
        if cfg.argos_require_auth:
            raise HTTPException(status_code=401, detail="Authentication required")
        return ensure_default_admin(session)

    def _require_admin(request: Request, session) -> User:
        caller = _require_caller(request, session)
        if not caller.is_admin:
            raise HTTPException(status_code=403, detail="Admin privileges required")
        return caller

    def _assert_item_owner_or_admin(item: WatchItem, request: Request) -> None:
        uid = getattr(request.state, "user_id", None)
        is_admin = bool(getattr(request.state, "is_admin", False))
        if uid is not None and not is_admin and item.user_id != uid:
            raise HTTPException(status_code=403, detail="Forbidden for non-owner")

    @app.middleware("http")
    async def api_key_guard(request: Request, call_next):
        request.state.user_id = None
        request.state.is_admin = False
        request.state.authenticated = False
        request.state.auth_method = "none"

        path = request.url.path
        method = request.method.upper()

        with get_session() as session:
            caller, ok, auth_method = _resolve_caller(request, session)

        if auth_method == "invalid_token":
            return JSONResponse(status_code=401, content={"detail": "Invalid API token"})

        if caller is not None and ok:
            request.state.user_id = caller.id
            request.state.is_admin = caller.is_admin
            request.state.authenticated = True
            request.state.auth_method = auth_method
        elif path.startswith("/api/") and not _is_public_api_path(path, method):
            if cfg.argos_require_auth:
                return JSONResponse(status_code=401, content={"detail": "Authentication required"})
            if cfg.argos_api_key and method in ("POST", "PATCH", "PUT", "DELETE"):
                return JSONResponse(status_code=401, content={"detail": "Invalid or missing API key"})

        return await call_next(request)

    app.state.settings = cfg
    app.state.bot = bot
    app.state.scheduler = scheduler
    _STATIC_DIR.mkdir(parents=True, exist_ok=True)
    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    if (_DIST_DIR / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=str(_DIST_DIR / "assets")), name="assets")

    def _render_spa(request: Request) -> HTMLResponse:
        authenticated = bool(getattr(request.state, "authenticated", False))
        uid = getattr(request.state, "user_id", None)
        with get_session() as session:
            caller = session.get(User, uid) if (authenticated and uid) else None
            bootstrap: Dict[str, Any] = {
                "version": __version__,
                "require_auth": cfg.argos_require_auth,
                "authenticated": bool(caller is not None),
                "user": _serialize_user(caller) if caller else None,
            }
            if caller is not None:
                bootstrap["dashboard"] = build_dashboard_payload(session, cfg)
        safe_json = (
            json.dumps(bootstrap)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )
        dist_index = _DIST_DIR / "index.html"
        if dist_index.is_file():
            html = dist_index.read_text(encoding="utf-8")
            inject = f'<script id="argos-bootstrap" type="application/json">{safe_json}</script>'
            if "</head>" in html:
                html = html.replace("</head>", f"{inject}\n</head>", 1)
            else:
                html = html + inject
            return HTMLResponse(content=html)

        with get_session() as session:
            payload = (
                build_dashboard_payload(session, cfg)
                if caller
                else {"items": [], "summary": {}}
            )
        safe_legacy = (
            json.dumps(payload)
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("&", "\\u0026")
        )
        return templates.TemplateResponse(
            request=request,
            name="dashboard.html",
            context={
                "initial_json": safe_legacy,
                "summary": payload.get("summary", {"watches_active": 0, "watches_hot": 0, "viable_secondhand_count": 0, "below_target_retail_count": 0, "open_gaps_count": 0}),
                "version": __version__,
            },
        )

    @app.get("/api/health")
    def health() -> dict:
        try:
            check_db_health()
        except Exception as exc:
            raise HTTPException(status_code=503, detail=f"DB unhealthy: {exc}") from exc
        provs = list_providers(cfg)
        configured_count = sum(1 for p in provs if p["configured"])
        with get_session() as session:
            active_watches = (
                session.scalar(
                    select(func.count(WatchItem.id)).where(WatchItem.status == "active")
                )
                or 0
            )
            queued_research = (
                session.scalar(
                    select(func.count(WatchItem.id)).where(
                        WatchItem.research_status.in_(("queued", "researching"))
                    )
                )
                or 0
            )
            from argos.job_queue import get_queue_stats

            queue_stats = get_queue_stats(session)
        return {
            "status": "ok",
            "version": __version__,
            "role": cfg.argos_role,
            "providers_configured": configured_count,
            "active_watches": int(active_watches),
            "queued_research": int(queued_research),
            "queue_stats": queue_stats,
            "queued_research": int(queued_research),
        }

    @app.get("/", response_class=HTMLResponse)
    @app.get("/wishlists", response_class=HTMLResponse)
    @app.get("/deals", response_class=HTMLResponse)
    @app.get("/admin", response_class=HTMLResponse)
    @app.get("/invite/{raw_token}", response_class=HTMLResponse)
    @app.get("/reset/{raw_token}", response_class=HTMLResponse)
    def spa_routes(request: Request):
        return _render_spa(request)

    @app.get("/api/dashboard")
    def get_dashboard(request: Request, user_id: Optional[int] = Query(default=None)) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            return build_dashboard_payload(session, cfg, user_id=user_id)

    @app.get("/api/me")
    def get_me(request: Request) -> dict:
        with get_session() as session:
            user = _require_caller(request, session)
            return _serialize_user(user)

    @app.get("/api/auth/me")
    def get_auth_state(request: Request) -> dict:
        with get_session() as session:
            ensure_default_admin(session)
            uid = getattr(request.state, "user_id", None)
            authenticated = bool(getattr(request.state, "authenticated", False)) and uid is not None
            user = session.get(User, uid) if authenticated else None
            rem = count_remaining_recovery_codes(session, user.id) if user else 0
            return {
                "authenticated": bool(user is not None),
                "require_auth": cfg.argos_require_auth,
                "auth_method": getattr(request.state, "auth_method", "none"),
                "user": _serialize_user(user) if user else None,
                "remaining_recovery_codes": rem,
                "notifications": {
                    "pushover_enabled": cfg.enable_pushover,
                    "pushover_server_app_configured": bool(cfg.pushover_app_token.strip()),
                    "telegram_bot_configured": bool(cfg.telegram_bot_token.strip()),
                    "telegram_bot_handle": "@awdargos_bot",
                },
            }

    @app.post("/api/auth/login")
    def post_login(body: LoginRequest, request: Request) -> Response:
        with get_session() as session:
            ensure_default_admin(session)
            u: Optional[User] = None
            if body.api_token:
                u = session.scalar(select(User).where(User.api_token == body.api_token.strip()))
                if not u:
                    raise HTTPException(status_code=401, detail="Invalid API token")
            else:
                uname = (body.username or "").strip().lower()
                u = session.scalar(select(User).where(User.username == uname))
                if not u:
                    raise HTTPException(status_code=401, detail="Unknown username")
                if u.password_hash and not verify_password(body.password, u.password_hash):
                    raise HTTPException(status_code=401, detail="Incorrect password")
                if not u.password_hash and body.password and cfg.argos_require_auth:
                    raise HTTPException(
                        status_code=401,
                        detail="Account has no password yet; set one via recovery/admin reset",
                    )

            rem = count_remaining_recovery_codes(session, u.id)
            resp = JSONResponse(
                content={
                    "user": _serialize_user(u),
                    "api_token": u.api_token,
                    "remaining_recovery_codes": rem,
                }
            )
            _set_session_cookie(resp, request, u.id, session)
            return resp

    @app.post("/api/auth/logout")
    def post_logout() -> Response:
        resp = JSONResponse(content={"ok": True})
        resp.delete_cookie(SESSION_COOKIE_NAME, path="/")
        return resp

    @app.post("/api/auth/recovery-codes/regenerate")
    def post_regenerate_recovery_codes(request: Request) -> dict:
        with get_session() as session:
            caller = _require_caller(request, session)
            codes = issue_recovery_codes(session, caller.id, count=8)
            return {"recovery_codes": codes, "remaining_recovery_codes": len(codes)}

    @app.post("/api/auth/recover")
    def post_recover_password(body: RecoverPasswordRequest, request: Request) -> Response:
        uname = body.username.strip().lower()
        with get_session() as session:
            u = session.scalar(select(User).where(User.username == uname))
            if not u or not consume_recovery_code(session, u.id, body.recovery_code):
                raise HTTPException(status_code=401, detail="Invalid username or recovery code")
            u.password_hash = hash_password(body.new_password)
            rem = count_remaining_recovery_codes(session, u.id)
            resp = JSONResponse(
                content={
                    "ok": True,
                    "user": _serialize_user(u),
                    "remaining_recovery_codes": rem,
                }
            )
            _set_session_cookie(resp, request, u.id, session)
            return resp

    @app.get("/api/invites")
    def list_invites(request: Request) -> List[dict]:
        with get_session() as session:
            _require_admin(request, session)
            rows = session.scalars(select(InviteLink).order_by(InviteLink.id.desc())).all()
            now = utcnow()
            return [
                {
                    "id": r.id,
                    "label": r.label,
                    "invited_email": getattr(r, "invited_email", None),
                    "role_is_admin": r.role_is_admin,
                    "max_uses": r.max_uses,
                    "uses_count": r.uses_count,
                    "expires_at": r.expires_at.isoformat() if r.expires_at else None,
                    "revoked_at": r.revoked_at.isoformat() if r.revoked_at else None,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                    "status": invite_status_label(r, now),
                    "is_active": invite_status_label(r, now) == "active",
                }
                for r in rows
            ]

    @app.post("/api/invites")
    async def post_create_invite(body: InviteCreateRequest, request: Request) -> dict:
        clean_email = (body.invited_email or "").strip().lower()
        if clean_email and ("@" not in clean_email or "." not in clean_email.split("@", 1)[-1]):
            raise HTTPException(status_code=400, detail="Enter a valid invitee email address")

        with get_session() as session:
            caller = _require_admin(request, session)
            invite, raw_token = create_invite_link(
                session,
                created_by_user_id=caller.id,
                label=body.label,
                invited_email=clean_email,
                max_uses=body.max_uses,
                expires_hours=body.expires_hours,
                role_is_admin=body.role_is_admin,
            )
            origin = _base_origin(request, cfg)
            worker_url = sign_worker_invite_token(invite, cfg) if not clean_email else None
            invite_mode = "email_presync" if clean_email else ("worker_edge" if worker_url else "local")
            out = {
                "id": invite.id,
                "label": invite.label,
                "invited_email": invite.invited_email,
                "raw_token": raw_token,
                "invite_url": worker_url or f"{origin}/invite/{raw_token}",
                "invite_mode": invite_mode,
                "max_uses": invite.max_uses,
                "expires_at": invite.expires_at.isoformat() if invite.expires_at else None,
                "role_is_admin": invite.role_is_admin,
                "cf_access_synced": False,
                "cf_access_error": "",
            }

        if clean_email:
            try:
                sync_res = await sync_cf_access_allow_email(clean_email, cfg)
                out["cf_access_synced"] = bool(sync_res.get("synced"))
                if not out["cf_access_synced"]:
                    out["cf_access_error"] = str(sync_res.get("reason") or "Cloudflare sync skipped")
            except Exception as exc:
                logger.warning("Cloudflare Access email sync failed for %s: %s", clean_email, exc)
                out["cf_access_error"] = str(exc)
        return out

    @app.get("/api/cloudflare/allow-emails")
    async def get_cloudflare_allow_emails(request: Request) -> dict:
        with get_session() as session:
            caller = _require_admin(request, session)
            caller_email = (caller.email or "").strip().lower()
        try:
            res = await list_cf_access_allow_emails(cfg)
            protected = set(protected_admin_emails(cfg))
            if caller_email:
                protected.add(caller_email)
            res["protected_emails"] = sorted(protected)
            return res
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Cloudflare API error: {exc}") from exc

    @app.post("/api/cloudflare/allow-email")
    async def post_cloudflare_allow_email(body: AllowEmailRequest, request: Request) -> dict:
        clean_email = body.email.strip().lower()
        if "@" not in clean_email or "." not in clean_email.split("@", 1)[-1]:
            raise HTTPException(status_code=400, detail="Enter a valid email address")
        with get_session() as session:
            _require_admin(request, session)
        try:
            return await sync_cf_access_allow_email(clean_email, cfg)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Cloudflare API error: {exc}") from exc

    @app.delete("/api/cloudflare/allow-email")
    async def delete_cloudflare_allow_email(
        request: Request, email: str = Query(..., min_length=3, max_length=255)
    ) -> dict:
        clean_email = email.strip().lower()
        if "@" not in clean_email:
            raise HTTPException(status_code=400, detail="Invalid email address")
        with get_session() as session:
            caller = _require_admin(request, session)
            caller_email = (caller.email or "").strip().lower()
        protected = set(protected_admin_emails(cfg))
        if caller_email:
            protected.add(caller_email)
        if clean_email in protected:
            raise HTTPException(status_code=400, detail="Cannot remove protected admin email")
        try:
            return await remove_cf_access_allow_email(clean_email, cfg)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Cloudflare API error: {exc}") from exc

    @app.delete("/api/invites/cleanup")
    def cleanup_inactive_invites(request: Request) -> dict:
        with get_session() as session:
            _require_admin(request, session)
            deleted = prune_inactive_invites(session, older_than_days=0)
            return {"deleted": deleted}

    class AiEndpointEntryRequest(BaseModel):
        id: str = ""
        name: str = Field(..., min_length=1, max_length=100)
        base_url: str = Field(default="", max_length=500)
        model: str = Field(default="", max_length=120)
        api_key: str = ""
        clear_api_key: bool = False
        clone_key_from_id: str = ""
        api_format: str = "auto"
        authorized_features: Dict[str, bool] = Field(default_factory=dict)

    class AiEndpointsUpdateRequest(BaseModel):
        active_endpoint_id: str = "local-ollama"
        endpoints: List[AiEndpointEntryRequest] = Field(..., min_length=1, max_length=25)

    class AiEndpointTestRequest(BaseModel):
        id: str = ""
        name: str = ""
        base_url: str = Field(default="", max_length=500)
        model: str = Field(default="", max_length=120)
        api_key: str = ""
        api_format: str = "auto"

    @app.get("/api/admin/ai-endpoints")
    def get_admin_ai_endpoints(request: Request) -> dict:
        with get_session() as session:
            _require_admin(request, session)
        return sanitize_ai_endpoints_config(load_ai_endpoints_config(cfg))

    @app.put("/api/admin/ai-endpoints")
    def put_admin_ai_endpoints(body: AiEndpointsUpdateRequest, request: Request) -> dict:
        with get_session() as session:
            _require_admin(request, session)
        saved = save_ai_endpoints_config(body.model_dump(), cfg)
        return sanitize_ai_endpoints_config(saved)

    @app.post("/api/admin/ai-endpoints/test")
    async def post_admin_ai_endpoint_test(body: AiEndpointTestRequest, request: Request) -> dict:
        with get_session() as session:
            _require_admin(request, session)
        current = load_ai_endpoints_config(cfg)
        existing_ep = next((e for e in current["endpoints"] if e["id"] == body.id.strip()), None)
        api_key = body.api_key.strip() or (existing_ep.get("api_key", "") if existing_ep else "")
        base_url = (body.base_url.strip() or (existing_ep.get("base_url", "") if existing_ep else "") or cfg.ollama_base_url).rstrip("/")
        model = body.model.strip() or (existing_ep.get("model", "") if existing_ep else "") or cfg.ollama_model
        if not base_url or not model:
            raise HTTPException(status_code=400, detail="Base URL and Model are required to test")
        fmt = resolve_ai_format(base_url, api_key, body.api_format)
        target = ResolvedAiEndpoint(
            endpoint_id=body.id.strip() or "test",
            name=body.name.strip() or model,
            base_url=base_url,
            model=model,
            api_key=api_key,
            api_format=fmt,
        )
        return await test_ai_endpoint(target, cfg)

    @app.delete("/api/invites/{invite_id}")
    async def revoke_invite(
        invite_id: int, request: Request, purge: bool = Query(default=False)
    ) -> dict:
        now_dt = utcnow()
        cleanup_email: Optional[str] = None
        with get_session() as session:
            _require_admin(request, session)
            invite = session.get(InviteLink, invite_id)
            if not invite:
                raise HTTPException(status_code=404, detail="Invite not found")
            jti = invite.token_hash[:16]
            invited_em = (invite.invited_email or "").strip().lower()
            invite.revoked_at = now_dt
            if purge:
                session.delete(invite)
            session.flush()
            if invited_em and invited_em not in protected_admin_emails(cfg):
                owned_user = session.scalar(select(User).where(func.lower(User.email) == invited_em))
                other_active = any(
                    invite_status_label(other, now_dt) == "active"
                    for other in session.scalars(
                        select(InviteLink).where(
                            InviteLink.id != invite_id,
                            func.lower(InviteLink.invited_email) == invited_em,
                        )
                    ).all()
                )
                if owned_user is None and not other_active:
                    cleanup_email = invited_em

        worker_revoked = False
        try:
            worker_revoked = await revoke_worker_invite(jti, cfg)
        except Exception as exc:
            logger.warning("Failed to propagate invite revoke (%s) to Worker: %s", jti, exc)

        cf_removed = False
        if cleanup_email:
            try:
                res = await remove_cf_access_allow_email(cleanup_email, cfg)
                cf_removed = bool(res.get("removed") and not res.get("already_absent"))
            except Exception as exc:
                logger.warning("Failed to remove revoked invite email %s from CF Access: %s", cleanup_email, exc)
        return {"revoked": invite_id, "worker_revoked": worker_revoked, "cf_access_removed": cf_removed}

    @app.get("/api/invites/{raw_token}")
    def preview_invite(raw_token: str, request: Request) -> dict:
        sso_email = _verified_cf_email(request)
        with get_session() as session:
            invite = find_valid_invite(session, raw_token)
            if not invite:
                raise HTTPException(status_code=404, detail="Invite link is invalid or expired")
            return {
                "valid": True,
                "label": invite.label,
                "role_is_admin": invite.role_is_admin,
                "remaining_uses": max(0, invite.max_uses - invite.uses_count),
                "expires_at": invite.expires_at.isoformat() if invite.expires_at else None,
                "sso_email": sso_email,
            }

    @app.get("/api/geo/lookup")
    async def api_geo_lookup(postal: str = Query(..., min_length=3, max_length=16)) -> dict:
        info = await lookup_postal_place(postal)
        if not info:
            raise HTTPException(status_code=404, detail="ZIP code not found")
        return info

    @app.post("/api/invites/{raw_token}/accept")
    async def accept_invite(raw_token: str, body: InviteAcceptRequest, request: Request) -> Response:
        uname = body.username.strip().lower().replace(" ", "_")
        if not uname or len(uname) < 2:
            raise HTTPException(status_code=400, detail="Username must be at least 2 characters")
        sso_email = _verified_cf_email(request)
        if not sso_email and len(body.password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
        if body.password and len(body.password) < 8:
            raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
        clean_postal = body.home_postal.strip()
        clean_city = body.home_city.strip()
        coords = await geocode_postal(clean_postal) if clean_postal else None
        place = await lookup_postal_place(clean_postal) if (clean_postal and not clean_city) else None
        if place and not clean_city:
            clean_city = place["label"]
        derived_slug = suggest_market_slug(clean_city.split(",")[0]) if clean_city else ""
        cl_site = (body.craigslist_site or derived_slug).strip().lower()
        fb_slug = (body.facebook_city_slug or cl_site or derived_slug).strip().lower()
        locale_ready = bool(clean_postal and (clean_city or cl_site))

        with get_session() as session:
            invite = find_valid_invite(session, raw_token)
            if not invite:
                raise HTTPException(status_code=404, detail="Invite link is invalid or expired")
            if session.scalar(select(User).where(User.username == uname)):
                raise HTTPException(status_code=409, detail="Username already exists")

            candidate_email = sso_email or (invite.invited_email or "").strip().lower() or None
            email_bind = None
            if candidate_email and not session.scalar(select(User).where(func.lower(User.email) == candidate_email)):
                email_bind = candidate_email
            u = User(
                username=uname,
                email=email_bind,
                display_name=body.display_name.strip(),
                password_hash=hash_password(body.password) if body.password else "",
                api_token=f"argos_{secrets.token_urlsafe(24)}",
                is_admin=bool(invite.role_is_admin),
                home_postal=clean_postal,
                home_city=clean_city,
                home_lat=coords[0] if coords else None,
                home_lon=coords[1] if coords else None,
                craigslist_site=cl_site,
                facebook_city_slug=fb_slug,
                locale_configured=locale_ready,
            )
            session.add(u)
            session.flush()
            invite.uses_count += 1
            recovery_codes = issue_recovery_codes(session, u.id, count=8)
            resp = JSONResponse(
                content={
                    "user": _serialize_user(u),
                    "api_token": u.api_token,
                    "recovery_codes": recovery_codes,
                }
            )
            _set_session_cookie(resp, request, u.id, session)
            return resp

    @app.post("/api/users/{user_id}/reset-link")
    def create_user_reset_link(user_id: int, request: Request) -> dict:
        with get_session() as session:
            caller = _require_admin(request, session)
            target = session.get(User, user_id)
            if not target:
                raise HTTPException(status_code=404, detail="User not found")
            row, raw_token = create_password_reset_token(
                session, user_id=target.id, created_by_user_id=caller.id, expires_minutes=15
            )
            origin = _base_origin(request, cfg)
            return {
                "user_id": target.id,
                "username": target.username,
                "raw_token": raw_token,
                "reset_url": f"{origin}/reset/{raw_token}",
                "expires_at": row.expires_at.isoformat(),
            }

    @app.get("/api/password-reset/{raw_token}")
    def preview_password_reset(raw_token: str) -> dict:
        with get_session() as session:
            row = find_valid_reset_token(session, raw_token)
            if not row:
                raise HTTPException(status_code=404, detail="Reset link is invalid or expired")
            user = session.get(User, row.user_id)
            if not user:
                raise HTTPException(status_code=404, detail="User not found")
            return {
                "valid": True,
                "username": user.username,
                "display_name": user.display_name,
                "expires_at": row.expires_at.isoformat(),
            }

    @app.post("/api/password-reset/{raw_token}")
    def confirm_password_reset(
        raw_token: str, body: ResetConfirmRequest, request: Request
    ) -> Response:
        with get_session() as session:
            row = find_valid_reset_token(session, raw_token)
            if not row:
                raise HTTPException(status_code=404, detail="Reset link is invalid or expired")
            user = session.get(User, row.user_id)
            if not user:
                raise HTTPException(status_code=404, detail="User not found")
            user.password_hash = hash_password(body.new_password)
            row.used_at = utcnow()
            codes = (
                issue_recovery_codes(session, user.id, count=8)
                if body.regenerate_recovery_codes
                else None
            )
            resp = JSONResponse(
                content={
                    "ok": True,
                    "user": _serialize_user(user),
                    "recovery_codes": codes,
                }
            )
            _set_session_cookie(resp, request, user.id, session)
            return resp

    @app.get("/api/users")
    def list_users(request: Request) -> List[dict]:
        with get_session() as session:
            _require_caller(request, session)
            users = session.scalars(select(User).order_by(User.id.asc())).all()
            return [_serialize_user(u) for u in users]

    @app.post("/api/users")
    async def create_user(body: UserCreateRequest, request: Request) -> dict:
        with get_session() as session:
            caller = _require_caller(request, session)
            if cfg.argos_require_auth and not caller.is_admin:
                raise HTTPException(status_code=403, detail="Only admins can directly create users")
        uname = body.username.strip().lower().replace(" ", "_")
        coords = await geocode_postal(body.home_postal)
        with get_session() as session:
            if session.scalar(select(User).where(User.username == uname)):
                raise HTTPException(status_code=409, detail="Username already exists")
            clean_email = body.email.strip().lower() if body.email else None
            u = User(
                username=uname,
                email=clean_email,
                display_name=body.display_name.strip(),
                password_hash=hash_password(body.password),
                api_token=f"argos_{secrets.token_urlsafe(24)}",
                is_admin=body.is_admin,
                home_postal=body.home_postal.strip() or cfg.home_postal,
                home_lat=coords[0] if coords else cfg.home_lat,
                home_lon=coords[1] if coords else cfg.home_lon,
                craigslist_site=(body.craigslist_site or cfg.craigslist_site).strip().lower(),
                facebook_city_slug=(body.facebook_city_slug or cfg.facebook_city_slug).strip().lower(),
                telegram_chat_id=body.telegram_chat_id,
            )
            session.add(u)
            session.flush()
            return _serialize_user(u, include_token=True)

    @app.patch("/api/users/{user_id}")
    async def patch_user(user_id: int, body: UserPatchRequest, request: Request) -> dict:
        caller_uid = getattr(request.state, "user_id", None)
        caller_admin = bool(getattr(request.state, "is_admin", False))
        if caller_uid is not None and not caller_admin and caller_uid != user_id:
            raise HTTPException(status_code=403, detail="Cannot edit another user's profile")
        updates = body.model_dump(exclude_unset=True)
        if "email" in updates:
            em = (updates["email"] or "").strip().lower()
            updates["email"] = em or None
        if "default_wishlist_visibility" in updates:
            vis = str(updates["default_wishlist_visibility"] or "private").strip().lower()
            if vis not in VALID_WISHLIST_VISIBILITIES:
                raise HTTPException(status_code=400, detail="Invalid wishlist visibility")
            updates["default_wishlist_visibility"] = vis
        coords = None
        if updates.get("home_postal") and "home_lat" not in updates:
            coords = await geocode_postal(str(updates["home_postal"]))
        with get_session() as session:
            u = session.get(User, user_id)
            if not u:
                raise HTTPException(status_code=404, detail="User not found")
            for po_field in ("pushover_user_key", "pushover_api_token", "pushover_device"):
                if po_field in updates:
                    updates[po_field] = str(updates[po_field] or "").strip()[:64]
            if "password" in updates:
                pw = str(updates.pop("password") or "")
                u.password_hash = hash_password(pw) if pw else ""
            for k, v in updates.items():
                setattr(u, k, v)
            if coords:
                u.home_lat, u.home_lon = coords
            if (
                any(f in updates for f in ("home_postal", "home_city", "craigslist_site", "facebook_city_slug"))
                and "locale_configured" not in updates
                and bool((u.home_postal or "").strip() and ((u.home_city or "").strip() or (u.craigslist_site or "").strip()))
            ):
                u.locale_configured = True
            session.flush()
            return _serialize_user(u)

    @app.delete("/api/users/{user_id}")
    async def delete_user(
        user_id: int, request: Request, revoke_cf_access: bool = Query(default=True)
    ) -> dict:
        removed_email: Optional[str] = None
        deleted_watches = 0
        with get_session() as session:
            caller = _require_admin(request, session)
            if caller.id == user_id:
                raise HTTPException(status_code=400, detail="Cannot delete your own account")
            target = session.get(User, user_id)
            if not target:
                raise HTTPException(status_code=404, detail="User not found")
            target_email = (target.email or "").strip().lower()
            if target.is_admin or (target_email and target_email in protected_admin_emails(cfg)):
                raise HTTPException(status_code=400, detail="Cannot delete admin account")

            for item in session.scalars(select(WatchItem).where(WatchItem.user_id == target.id)).all():
                session.delete(item)
                deleted_watches += 1
            for inv in session.scalars(select(InviteLink).where(InviteLink.created_by_user_id == target.id)).all():
                inv.created_by_user_id = None
            for rst in session.scalars(select(PasswordResetToken).where(PasswordResetToken.created_by_user_id == target.id)).all():
                rst.created_by_user_id = None

            if revoke_cf_access and target_email:
                removed_email = target_email
            public_wl_tok = (getattr(target, "public_wishlist_token", "") or "").strip()
            uname = target.username
            session.delete(target)
            session.flush()

        if public_wl_tok:
            try:
                await delete_public_wishlist_snapshot(public_wl_tok, cfg)
            except Exception as exc:
                logger.warning("Failed to delete public wishlist for %s: %s", uname, exc)
        cf_removed = False
        if removed_email:
            try:
                res = await remove_cf_access_allow_email(removed_email, cfg)
                cf_removed = bool(res.get("removed"))
            except Exception as exc:
                logger.warning("Failed to remove deleted user %s from Cloudflare Access: %s", removed_email, exc)
        return {
            "deleted_user_id": user_id,
            "username": uname,
            "deleted_watches": deleted_watches,
            "cf_access_removed": cf_removed,
        }

    @app.post("/api/notifications/test")
    async def post_test_notification(body: TestNotificationRequest, request: Request) -> dict:
        with get_session() as session:
            caller = _require_caller(request, session)
            tg_chat = caller.telegram_chat_id
            po_user = (getattr(caller, "pushover_user_key", "") or "").strip()
            po_token = resolve_pushover_token(caller, cfg)
            po_device = (getattr(caller, "pushover_device", "") or "").strip()
            uname = caller.username

        if body.channel == "pushover":
            if not cfg.enable_pushover:
                raise HTTPException(status_code=400, detail="Pushover notifications are disabled on the server")
            if not po_user:
                raise HTTPException(status_code=400, detail="Enter your Pushover User Key first")
            if not po_token:
                raise HTTPException(
                    status_code=400,
                    detail="Enter a Pushover Application API Token (or configure PUSHOVER_APP_TOKEN on the server)",
                )
            try:
                await send_pushover_message(
                    user_key=po_user,
                    app_token=po_token,
                    title="Argos Test Notification",
                    message=f"Pushover is connected for @{uname}. Deal alerts will appear here.",
                    url=_base_origin(request, cfg),
                    url_title="Open Argos",
                    device=po_device,
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            return {"ok": True, "channel": "pushover"}

        if not tg_chat:
            raise HTTPException(status_code=400, detail="Enter your Telegram Chat ID first")
        if not cfg.telegram_bot_token.strip():
            raise HTTPException(status_code=400, detail="Telegram bot token is not configured on the server")
        try:
            await send_telegram_text(
                cfg.telegram_bot_token,
                int(tg_chat),
                f"🛡 <b>Argos Test Notification</b>\nTelegram alerts are connected for <code>@{uname}</code>.",
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return {"ok": True, "channel": "telegram"}

    @app.get("/api/extension/bootstrap")
    def get_extension_bootstrap(request: Request) -> dict:
        with get_session() as session:
            caller = _require_caller(request, session)
            users = session.scalars(select(User).order_by(User.id.asc())).all()
            return {
                "user": _serialize_user(caller, include_token=True),
                "api_token": caller.api_token,
                "shareable_users": [
                    {"id": u.id, "username": u.username, "display_name": u.display_name}
                    for u in users
                    if u.id != caller.id
                ],
            }

    @app.post("/api/extension/clip")
    def post_extension_clip(body: ExtensionClipRequest, request: Request) -> dict:
        vis = (body.wishlist_visibility or "private").strip().lower()
        if vis not in VALID_WISHLIST_VISIBILITIES:
            raise HTTPException(status_code=400, detail="Invalid wishlist_visibility")
        with get_session() as session:
            caller = _require_caller(request, session)
            caller_id = caller.id
        clean_url = body.url.strip()
        raw_req = body.title.strip() or clean_url
        item_id = enqueue_item_research(
            raw_request=raw_req,
            settings=cfg,
            is_hot=body.is_hot,
            auto_activate=True,
            user_id=caller_id,
            watch_mode=body.watch_mode,
            watch_url=clean_url,
            max_price_usd=body.price_usd,
            custom_name=body.title.strip(),
            image_url=body.image_url,
            is_wishlisted=body.is_wishlisted,
            wishlist_visibility=vis,
            wishlist_notes=body.wishlist_notes,
        )
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            assert item is not None
            if body.shared_viewer_ids:
                set_item_share_viewer_ids(session, item.id, item.user_id, body.shared_viewer_ids)
                session.refresh(item)
            return _serialize_item(item, include_details=True)

    @app.get("/api/items/{item_id}/image")
    def get_item_image(item_id: int) -> Response:
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            if item.image_data:
                return Response(
                    content=item.image_data,
                    media_type=item.image_mime or "image/jpeg",
                    headers={"Cache-Control": "public, max-age=86400"},
                )
            if item.image_url and item.image_url.startswith("https://"):
                return RedirectResponse(url=item.image_url, status_code=302)
            svg = fallback_svg_for_category(item.category, item.name)
            return Response(
                content=svg,
                media_type="image/svg+xml",
                headers={"Cache-Control": "public, max-age=3600"},
            )

    @app.post("/api/items/{item_id}/refresh-image")
    async def refresh_item_image(
        item_id: int, body: Optional[RefreshImageRequest] = None
    ) -> dict:
        body = body or RefreshImageRequest()
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            item_name = item.name
            queries = list(item.search_queries or [])
            retail_urls: List[str] = []
            for lst in item.listings:
                if not (lst.image_url and lst.image_url.startswith("https://")):
                    continue
                if lst.state in (
                    "ignored",
                    "quiesced_wrong_item",
                    "quiesced_distance",
                    "quiesced_expired",
                    "quiesced_false_positive",
                ):
                    continue
                if lst.condition != "new":
                    continue
                reason = lst.deal_reason or ""
                if reason.startswith(
                    ("ai_rejected:", "negative_keyword:", "missing_required_token", "universal_negative:")
                ):
                    continue
                retail_urls.append(lst.image_url)
            old_url = item.image_url

        excludes = set(body.exclude_urls or [])
        if body.alternative and old_url:
            excludes.add(old_url)

        meta = await fetch_product_image(
            item_name=item_name,
            search_queries=queries,
            retail_urls=retail_urls,
            preferred_url=body.image_url,
            exclude_urls=excludes,
            searxng_url=cfg.searxng_url,
        )
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            item.image_url = str(meta.get("image_url") or "")
            item.image_data = meta.get("image_data")
            item.image_mime = str(meta.get("image_mime") or "")
            item.updated_at = utcnow()
            session.flush()
            out = _serialize_item(item)
            out["image_bytes"] = len(item.image_data or b"")
            return out

    @app.get("/api/items")
    def get_items(request: Request, user_id: Optional[int] = Query(default=None)) -> List[dict]:
        with get_session() as session:
            _require_caller(request, session)
            stmt = (
                select(WatchItem)
                .options(
                    selectinload(WatchItem.benchmarks),
                    selectinload(WatchItem.run_states),
                    selectinload(WatchItem.item_shares),
                )
                .order_by(WatchItem.id.asc())
            )
            if user_id is not None:
                stmt = stmt.where(WatchItem.user_id == user_id)
            items = session.scalars(stmt).all()
            return [_serialize_item(it, include_details=True) for it in items]

    @app.post("/api/items/induct")
    async def api_induct_item(req: InductRequest, request: Request) -> dict:
        vis = (req.wishlist_visibility or "private").strip().lower()
        if vis not in VALID_WISHLIST_VISIBILITIES:
            raise HTTPException(status_code=400, detail="Invalid wishlist_visibility")

        is_wishlist_only = str(req.watch_mode or "").strip().lower() == "wishlist_only"
        if req.override_payload is None and not is_wishlist_only:
            ok_spec, spec_err = validate_watch_specificity(
                req.raw_request,
                watch_url=req.watch_url or req.pinned_url,
                watch_mode=req.watch_mode,
            )
            if not ok_spec:
                raise HTTPException(status_code=422, detail=spec_err)

        with get_session() as session:
            caller = _require_caller(request, session)
            if cfg.argos_require_auth and req.override_payload is None and not is_wishlist_only and not getattr(caller, "locale_configured", True):
                raise HTTPException(
                    status_code=400,
                    detail="Please set your ZIP code and town/city before adding watches.",
                )
            caller_uid = caller.id
            caller_admin = bool(caller.is_admin)

        if is_wishlist_only:
            clean_link = (req.pinned_url or req.watch_url or "").strip()
            title = (req.custom_name or req.raw_request or "").strip()[:255] or "Wishlist Item"
            requested_gl_ids = sorted({int(gid) for gid in (req.gift_list_ids or []) if gid is not None})
            sync_owner_ids = {caller_uid}
            with get_session() as session:
                for gid in requested_gl_ids:
                    gl = session.get(GiftList, gid)
                    if not gl:
                        raise HTTPException(status_code=400, detail=f"Invalid gift_list_id: {gid}")
                    collab_ids = {c.user_id for c in (gl.collaborators or [])}
                    if not caller_admin and gl.owner_user_id != caller_uid and caller_uid not in collab_ids:
                        raise HTTPException(status_code=400, detail=f"Invalid gift_list_id: {gid}")
                    sync_owner_ids.add(gl.owner_user_id)
                item = WatchItem(
                    user_id=caller_uid,
                    name=title,
                    raw_request=req.raw_request or title,
                    category="wishlist_only",
                    search_queries=[],
                    required_tokens=[],
                    negative_keywords=[],
                    retail_baseline_usd=req.max_price_usd,
                    active_providers=[],
                    watch_mode="wishlist_only",
                    watch_url=clean_link,
                    pinned_url=clean_link,
                    status="active",
                    research_status="ready",
                    research_error="",
                    is_wishlisted=bool(req.is_wishlisted or not requested_gl_ids),
                    wishlist_visibility=vis,
                    wishlist_notes=(req.wishlist_notes or "").strip(),
                    gift_list_id=requested_gl_ids[0] if requested_gl_ids else None,
                    induction_summary="Static wishlist link (no price scraping).",
                    image_url=(req.image_url or "").strip()[:1000],
                )
                session.add(item)
                session.flush()
                for gid in requested_gl_ids:
                    session.add(WatchItemGiftList(watch_item_id=item.id, gift_list_id=gid))
                unified_ids = set(
                    session.scalars(
                        select(GiftList.id).where(
                            GiftList.owner_user_id.in_(sync_owner_ids),
                            GiftList.is_unified.is_(True),
                        )
                    ).all()
                )
                sync_gl_ids = sorted(set(requested_gl_ids) | unified_ids)
                session.flush()
                session.refresh(item)
                serialized = _serialize_item(item, include_details=True)
            await _safe_sync_public_wishlist(caller_uid)
            for gid in sync_gl_ids:
                await _safe_sync_gift_list(gid)
            return serialized
        if req.async_research and req.override_payload is None:
            item_id = enqueue_item_research(
                raw_request=req.raw_request,
                settings=cfg,
                is_hot=req.is_hot,
                auto_activate=req.auto_activate,
                user_id=caller_uid,
                watch_mode=req.watch_mode,
                watch_url=req.watch_url,
                max_price_usd=req.max_price_usd,
                custom_name=req.custom_name,
                image_url=req.image_url,
                is_wishlisted=req.is_wishlisted,
                wishlist_visibility=vis,
                wishlist_notes=req.wishlist_notes,
                pinned_url=req.pinned_url,
                variant_specs=req.variant_specs,
            )
            with get_session() as session:
                item = session.get(WatchItem, item_id)
                assert item is not None
                if req.radius_miles is not None:
                    item.radius_miles = int(req.radius_miles)
                item.north_america_only = bool(req.north_america_only)
                item.max_active_deals = int(req.max_active_deals)
                if req.shared_viewer_ids:
                    set_item_share_viewer_ids(session, item.id, item.user_id, req.shared_viewer_ids)
                session.flush()
                session.refresh(item)
                return _serialize_item(item, include_details=True)

        override = dict(req.override_payload) if req.override_payload else None
        item_id = await induct_item(
            raw_request=req.raw_request,
            settings=cfg,
            is_hot=req.is_hot,
            auto_activate=req.auto_activate,
            override_payload=override,
            fetch_image=req.fetch_image,
            user_id=caller_uid,
            watch_mode=req.watch_mode,
            watch_url=req.watch_url,
            max_price_usd=req.max_price_usd,
            custom_name=req.custom_name,
            is_wishlisted=req.is_wishlisted,
            wishlist_visibility=vis,
            wishlist_notes=req.wishlist_notes,
            pinned_url=req.pinned_url,
            variant_specs=req.variant_specs,
        )
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            assert item is not None
            if req.radius_miles is not None:
                item.radius_miles = int(req.radius_miles)
            item.north_america_only = bool(req.north_america_only)
            item.max_active_deals = int(req.max_active_deals)
            if req.shared_viewer_ids:
                set_item_share_viewer_ids(session, item.id, item.user_id, req.shared_viewer_ids)
            session.flush()
            session.refresh(item)
            payload = _serialize_item(item, include_details=True)
            card_item = item if (req.notify_telegram and bot.is_enabled) else None
        if card_item is not None:
            await bot.send_induction_card(card_item)
        return payload

    @app.post("/api/items/induct-batch")
    async def api_induct_batch(body: BatchInductRequest, request: Request) -> dict:
        def _norm(val: str) -> str:
            return " ".join((val or "").strip().lower().split())

        existing_map: Dict[str, dict] = {}
        if body.skip_duplicates:
            with get_session() as session:
                for row in session.scalars(select(WatchItem)).all():
                    info = {"id": row.id, "name": row.name}
                    if row.name:
                        existing_map[_norm(row.name)] = info
                    if row.raw_request:
                        existing_map[_norm(row.raw_request)] = info

        created: List[dict] = []
        skipped: List[dict] = []
        errors: List[dict] = []

        for req in body.items:
            override = dict(req.override_payload) if req.override_payload else None
            if override is None:
                ok_spec, spec_err = validate_watch_specificity(
                    req.raw_request,
                    watch_url=req.watch_url or req.pinned_url,
                    watch_mode=req.watch_mode,
                )
                if not ok_spec:
                    errors.append({"raw_request": req.raw_request, "error": spec_err})
                    continue
            candidate_keys = [_norm(req.raw_request)]
            if override and override.get("name"):
                candidate_keys.append(_norm(str(override["name"])))

            if body.skip_duplicates:
                dup = next((existing_map[k] for k in candidate_keys if k in existing_map), None)
                if dup is not None:
                    skipped.append(
                        {
                            "raw_request": req.raw_request,
                            "existing_id": dup["id"],
                            "existing_name": dup["name"],
                            "reason": "duplicate",
                        }
                    )
                    continue

            try:
                item_id = await induct_item(
                    raw_request=req.raw_request,
                    settings=cfg,
                    is_hot=req.is_hot,
                    auto_activate=req.auto_activate,
                    override_payload=override,
                    fetch_image=req.fetch_image,
                    user_id=getattr(request.state, "user_id", None),
                )
                with get_session() as session:
                    item = session.get(WatchItem, item_id)
                    assert item is not None
                    if req.radius_miles is not None:
                        item.radius_miles = int(req.radius_miles)
                        session.flush()
                    payload = _serialize_item(item, include_details=True)
                    card_item = item if (req.notify_telegram and bot.is_enabled) else None
                if card_item is not None:
                    await bot.send_induction_card(card_item)
                created.append(payload)
                info = {"id": payload["id"], "name": payload["name"]}
                existing_map[_norm(payload["name"])] = info
                existing_map[_norm(req.raw_request)] = info
            except Exception as exc:
                errors.append({"raw_request": req.raw_request, "error": str(exc)})

        return {
            "created_count": len(created),
            "skipped_count": len(skipped),
            "error_count": len(errors),
            "created": created,
            "skipped": skipped,
            "errors": errors,
        }

    @app.patch("/api/items/{item_id}")
    async def patch_item(item_id: int, body: WatchPatchRequest, request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            _assert_item_owner_or_admin(item, request)
            updates = body.model_dump(exclude_unset=True)
            viewer_ids = updates.pop("shared_viewer_ids", None)
            old_gl_ids = {
                m.gift_list_id for m in (getattr(item, "gift_list_memberships", None) or [])
            }
            if getattr(item, "gift_list_id", None):
                old_gl_ids.add(item.gift_list_id)

            new_gl_ids: Optional[List[int]] = None
            if "gift_list_ids" in updates:
                raw_ids = updates.pop("gift_list_ids")
                updates.pop("gift_list_id", None)
                new_gl_ids = sorted({int(gid) for gid in (raw_ids or []) if gid is not None})
            elif "gift_list_id" in updates:
                single_id = updates.pop("gift_list_id")
                new_gl_ids = [int(single_id)] if single_id is not None else []

            if new_gl_ids is not None:
                gl_owner_ids: set[int] = {owner_id} if (owner_id := item.user_id) else set()
                caller_id = getattr(request.state, "user_id", None)
                is_admin = bool(getattr(request.state, "is_admin", False))
                for gid in new_gl_ids:
                    gl = session.get(GiftList, gid)
                    if not gl:
                        raise HTTPException(status_code=400, detail=f"Invalid gift_list_id: {gid}")
                    collab_ids = {c.user_id for c in (gl.collaborators or [])}
                    can_use = is_admin or (
                        caller_id is not None and (gl.owner_user_id == caller_id or caller_id in collab_ids)
                    ) or (caller_id is None and gl.owner_user_id == item.user_id)
                    if not can_use:
                        raise HTTPException(status_code=400, detail=f"Invalid gift_list_id: {gid}")
                    gl_owner_ids.add(gl.owner_user_id)
                existing_mems = list(getattr(item, "gift_list_memberships", None) or [])
                for mem in existing_mems:
                    if mem.gift_list_id not in new_gl_ids:
                        session.delete(mem)
                existing_set = {mem.gift_list_id for mem in existing_mems}
                for gid in new_gl_ids:
                    if gid not in existing_set:
                        session.add(WatchItemGiftList(watch_item_id=item.id, gift_list_id=gid))
                item.gift_list_id = new_gl_ids[0] if new_gl_ids else None
            if "wishlist_visibility" in updates:
                vis = str(updates["wishlist_visibility"] or "private").strip().lower()
                if vis not in VALID_WISHLIST_VISIBILITIES:
                    raise HTTPException(status_code=400, detail="Invalid wishlist_visibility")
                updates["wishlist_visibility"] = vis
            if "structured_spec" in updates:
                from argos.specs import normalize_structured_spec

                updates["structured_spec"] = normalize_structured_spec(
                    updates["structured_spec"],
                    name=str(updates.get("name") or item.name),
                    category=item.category,
                    negative_keywords=list(updates.get("negative_keywords") or item.negative_keywords or []),
                )
            old_watch_mode = getattr(item, "watch_mode", "deal")
            for field, val in updates.items():
                setattr(item, field, val)
            if (
                old_watch_mode == "in_stock"
                and getattr(item, "watch_mode", "deal") == "deal"
                and (list(item.active_providers or []) == ["stock_page"] or item.retail_baseline_usd is None)
            ):
                item.research_status = "queued"
                item.research_error = ""
                if list(item.active_providers or []) == ["stock_page"]:
                    from argos.providers.registry import default_active_providers

                    item.active_providers = default_active_providers()
                if cfg.enable_queue_dispatch:
                    from argos.job_queue import enqueue_job

                    enqueue_job(
                        session,
                        queue="ai",
                        job_type="reinduct_item",
                        watch_item_id=item.id,
                        payload={"fetch_image": True},
                        priority=2,
                    )
            if viewer_ids is not None:
                set_item_share_viewer_ids(session, item.id, item.user_id, viewer_ids)
            item.updated_at = utcnow()
            owner_id = item.user_id
            final_gl_ids = set(new_gl_ids) if new_gl_ids is not None else set(old_gl_ids)
            sync_owner_ids = set()
            if owner_id is not None:
                sync_owner_ids.add(owner_id)
            for gid in (old_gl_ids | final_gl_ids):
                g_row = session.get(GiftList, gid)
                if g_row:
                    sync_owner_ids.add(g_row.owner_user_id)
            unified_gl_ids = set(
                session.scalars(
                    select(GiftList.id).where(
                        GiftList.owner_user_id.in_(sync_owner_ids) if sync_owner_ids else False,
                        GiftList.is_unified.is_(True),
                    )
                ).all()
            ) if sync_owner_ids else set()
            sync_gl_ids = sorted(old_gl_ids | final_gl_ids | unified_gl_ids)
            touches_wishlist = (
                new_gl_ids is not None
                or any(
                    k in updates
                    for k in (
                        "is_wishlisted",
                        "wishlist_visibility",
                        "wishlist_notes",
                        "pinned_url",
                        "variant_specs",
                        "status",
                        "name",
                        "new_deal_target_usd",
                        "retail_baseline_usd",
                    )
                )
            )
            session.flush()
            session.refresh(item)
            serialized = _serialize_item(item, include_details=True)
        if touches_wishlist:
            await _safe_sync_public_wishlist(owner_id)
            for gid in sync_gl_ids:
                await _safe_sync_gift_list(gid)
        return serialized

    @app.post("/api/items/{item_id}/benchmarks")
    def add_item_benchmark(item_id: int, body: BenchmarkRequest, request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            bench = PriceBenchmark(
                watch_item_id=item.id,
                source=body.source[:120],
                market_type=body.market_type[:20],
                price_usd=round(float(body.price_usd), 2),
                url=body.url[:1000],
                title=body.title[:250],
            )
            session.add(bench)
            item.updated_at = utcnow()
            session.flush()
            return {
                "id": bench.id,
                "watch_item_id": item.id,
                "source": bench.source,
                "market_type": bench.market_type,
                "price_usd": bench.price_usd,
                "url": bench.url,
            }

    @app.post("/api/items/{item_id}/retailer-feedback")
    def post_retailer_feedback(item_id: int, body: RetailerFeedbackRequest) -> dict:
        clean_dom = body.domain.strip().lower().removeprefix("www.")
        act = body.action.strip().lower()
        if act not in ("remove", "scrape_issue", "expired"):
            raise HTTPException(
                status_code=400, detail="action must be 'remove', 'scrape_issue', or 'expired'"
            )
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            if act == "remove":
                kept = [
                    tr
                    for tr in (item.trusted_retailers or [])
                    if not (
                        isinstance(tr, dict)
                        and str(tr.get("domain") or "").strip().lower().removeprefix("www.")
                        == clean_dom
                    )
                ]
                item.trusted_retailers = kept
                item.updated_at = utcnow()
                session.flush()
                return {
                    "status": "removed",
                    "domain": clean_dom,
                    "trusted_retailers_count": len(kept),
                }
            if act == "expired":
                expired_listings = 0
                listings = session.scalars(
                    select(Listing).where(Listing.watch_item_id == item.id)
                ).all()
                for lst in listings:
                    if lst.state in ("quiesced_expired", "quiesced_wrong_item", "bought"):
                        continue
                    lst_dom = domain_of(lst.url) or lst.provider.lower().removeprefix("www.")
                    if lst_dom == clean_dom:
                        apply_listing_feedback(
                            session,
                            lst.id,
                            "expired",
                            cfg,
                            notes=body.notes.strip() or "retailer_feedback",
                        )
                        expired_listings += 1
                deleted_benchmarks = 0
                benchmarks = session.scalars(
                    select(PriceBenchmark).where(PriceBenchmark.watch_item_id == item.id)
                ).all()
                for bm in benchmarks:
                    bm_dom = (
                        (urlparse(bm.url or "").netloc or "").lower().removeprefix("www.")
                        or (bm.source or "").strip().lower().removeprefix("www.")
                    )
                    if bm_dom == clean_dom:
                        session.delete(bm)
                        deleted_benchmarks += 1
                item.updated_at = utcnow()
                session.flush()
                return {
                    "status": "expired",
                    "domain": clean_dom,
                    "deleted_benchmarks": deleted_benchmarks,
                    "expired_listings": expired_listings,
                }
            reason = body.notes.strip() or f"User reported retailer/scrape issue on {clean_dom}"
            gap = upsert_provider_gap(
                session=session,
                domain=clean_dom,
                retailer_name=clean_dom,
                recommended_by="user_retailer_feedback",
                reason=reason,
                sample_item=item.name,
                reopen=True,
            )
            session.flush()
            return {
                "status": "logged",
                "provider_gap_id": gap.id,
                "provider_gap_domain": gap.domain,
            }

    @app.delete("/api/items/{item_id}")
    async def delete_item(item_id: int, request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            _assert_item_owner_or_admin(item, request)
            owner_id = item.user_id if item.is_wishlisted else None
            session.delete(item)
        if owner_id is not None:
            await _safe_sync_public_wishlist(owner_id)
        return {"deleted": item_id}

    @app.post("/api/items/reinduct-all")
    async def api_reinduct_all(request: Request, status: str = Query(default="active")) -> dict:
        with get_session() as session:
            _require_admin(request, session)
            stmt = select(WatchItem).order_by(WatchItem.id.asc())
            if status != "all":
                stmt = stmt.where(WatchItem.status == status)
            item_ids = [r.id for r in session.scalars(stmt).all()]

        refreshed: List[dict] = []
        errors: List[dict] = []
        for idx, iid in enumerate(item_ids):
            if idx > 0:
                await asyncio.sleep(1.5)
            try:
                res = await reinduct_item(iid, cfg)
                if res:
                    refreshed.append(res)
            except Exception as exc:
                errors.append({"id": iid, "error": str(exc)})
        return {
            "refreshed_count": len(refreshed),
            "error_count": len(errors),
            "items": refreshed,
            "errors": errors,
        }

    @app.post("/api/items/{item_id}/reinduct")
    async def api_reinduct_item(
        item_id: int, request: Request, async_research: bool = Query(default=False)
    ) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            _assert_item_owner_or_admin(item, request)
            if async_research:
                item.research_status = "queued"
                item.research_error = ""
                item.updated_at = utcnow()
                session.flush()
                return _serialize_item(item, include_details=True)

        res = await reinduct_item(item_id, cfg)
        if not res:
            raise HTTPException(status_code=404, detail="Watch item not found")
        with get_session() as session:
            item = session.get(WatchItem, item_id)
            assert item is not None
            return _serialize_item(item, include_details=True)

    @app.get("/api/digest")
    def get_digest(request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            return {"close_to_target": build_close_to_target_digest(session)}

    @app.post("/api/items/{item_id}/check")
    async def check_item(item_id: int, request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Watch item not found")
            _assert_item_owner_or_admin(item, request)
        try:
            return await run_item_scan_now(
                item_id,
                settings=cfg,
                alert_cb=build_alert_dispatcher(cfg, bot=bot),
            )
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.get("/api/listings")
    def get_listings(
        request: Request,
        watch_item_id: Optional[int] = Query(default=None),
        state: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> List[dict]:
        with get_session() as session:
            _require_caller(request, session)
            stmt = select(Listing).order_by(Listing.last_seen_at.desc()).limit(limit)
            if watch_item_id is not None:
                stmt = stmt.where(Listing.watch_item_id == watch_item_id)
            if state:
                stmt = stmt.where(Listing.state == state)
            rows = session.scalars(stmt).all()
            return [_serialize_listing(r) for r in rows]

    @app.post("/api/listings/{listing_id}/feedback")
    def post_feedback(listing_id: int, body: FeedbackRequest, request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            try:
                res = apply_listing_feedback(
                    session, listing_id, body.action, cfg, notes=body.notes
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if not res:
                raise HTTPException(status_code=404, detail="Listing not found")
            return res

    @app.post("/api/ingest")
    async def ingest_listing(body: IngestRequest, request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
        raw = RawListing(
            provider=body.source,
            external_id=body.external_id,
            url=body.url,
            title=body.title,
            price_usd=body.price_usd,
            shipping_usd=body.shipping_usd,
            condition=body.condition,
            description=body.description,
            location_text=body.location_text,
            distance_miles=body.distance_miles,
            image_url=body.image_url,
            market_type=body.market_type,
        )
        return await ingest_external_listing(
            raw=raw,
            settings=cfg,
            watch_item_id=body.watch_item_id,
            alert_cb=build_alert_dispatcher(cfg, bot=bot),
        )

    @app.get("/api/wishlists")
    async def get_wishlists(request: Request) -> dict:
        owner_tokens: Dict[int, str] = {}
        with get_session() as session:
            caller = _require_caller(request, session)
            payload = build_wishlist_payload(session, cfg, viewer_user_id=caller.id)
            users = session.scalars(select(User).order_by(User.id.asc())).all()
            payload["shareable_users"] = [
                {"id": u.id, "username": u.username, "display_name": u.display_name}
                for u in users
                if u.id != caller.id
            ]
            payload["public_share"] = _public_share_info(caller)
            for u in users:
                if u.id != caller.id:
                    tok = (getattr(u, "public_wishlist_token", "") or "").strip()
                    if tok:
                        owner_tokens[u.id] = tok

        # Merge anonymous public edge claims ONLY into other owners' shared items (never caller's own!)
        for group in payload.get("shared") or []:
            owner_id = (group.get("owner") or {}).get("id")
            tok = owner_tokens.get(owner_id)
            if not tok:
                continue
            edge_claimed_ids = await fetch_edge_claims(tok, cfg)
            if not edge_claimed_ids:
                continue
            for it in group.get("items") or []:
                if it.get("id") in edge_claimed_ids and not (it.get("claim") or {}).get("is_claimed"):
                    it["claim"] = {
                        "is_claimed": True,
                        "claim_status": "Already claimed anonymously",
                        "claimed_by_me": False,
                        "claimed_at": None,
                    }
        return payload

    @app.post("/api/wishlists/public-share")
    async def post_wishlist_public_share(
        body: PublicWishlistShareRequest, request: Request
    ) -> dict:
        old_token = ""
        enable_sync = False
        with get_session() as session:
            caller = _require_caller(request, session)
            caller_id = caller.id
            cur_tok = (getattr(caller, "public_wishlist_token", "") or "").strip()
            if body.allow_claim is not None:
                caller.public_wishlist_allow_claim = bool(body.allow_claim)
            if not body.enabled:
                old_token = cur_tok
                caller.public_wishlist_token = ""
            else:
                if body.rotate or not cur_tok:
                    old_token = cur_tok
                    caller.public_wishlist_token = f"wl_{secrets.token_urlsafe(18)}"
                enable_sync = True
            session.flush()
            info = _public_share_info(caller)

        if old_token:
            try:
                await delete_public_wishlist_snapshot(old_token, cfg)
            except Exception as exc:
                logger.warning("Failed deleting old public wishlist snapshot: %s", exc)
        if enable_sync:
            try:
                info["synced"] = await sync_public_wishlist_for_user(caller_id, cfg)
            except Exception as exc:
                raise HTTPException(
                    status_code=502, detail=f"Could not sync wishlist to Cloudflare Worker: {exc}"
                ) from exc
        else:
            info["synced"] = True
        return info

    @app.put("/api/wishlists/circle")
    def update_wishlist_circle(body: WishlistCircleRequest, request: Request) -> dict:
        vis = (body.default_wishlist_visibility or "private").strip().lower()
        if vis not in VALID_WISHLIST_VISIBILITIES:
            raise HTTPException(status_code=400, detail="Invalid default_wishlist_visibility")
        with get_session() as session:
            caller = _require_caller(request, session)
            caller.default_wishlist_visibility = vis
            saved_ids = set_owner_circle_viewer_ids(session, caller.id, body.viewer_ids)
            session.flush()
            return {
                "default_wishlist_visibility": caller.default_wishlist_visibility,
                "circle_viewer_ids": saved_ids,
            }

    @app.post("/api/wishlists/items/{item_id}/claim")
    async def claim_wishlist_item(item_id: int, body: WishlistClaimRequest, request: Request) -> dict:
        with get_session() as session:
            caller = _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item or not item.is_wishlisted:
                raise HTTPException(status_code=404, detail="Wishlist item not found")
            if item.user_id == caller.id:
                raise HTTPException(
                    status_code=403, detail="Owners cannot view or claim their own wishlist gifts"
                )
            if not can_viewer_see_wishlist_item(session, item, caller.id):
                raise HTTPException(status_code=403, detail="Wishlist item is not shared with you")

            existing = session.scalar(
                select(WishlistClaim).where(WishlistClaim.watch_item_id == item.id)
            )
            if existing:
                if existing.claimed_by_user_id == caller.id:
                    return serialize_anonymous_claim_for_viewer(item, existing, caller.id) or {}
                raise HTTPException(status_code=409, detail="Already claimed")

            claim = WishlistClaim(
                watch_item_id=item.id,
                claimed_by_user_id=caller.id,
                note=body.note.strip(),
            )
            owner_id = item.user_id
            session.add(claim)
            session.flush()
            out = serialize_anonymous_claim_for_viewer(item, claim, caller.id) or {}
        await _safe_sync_public_wishlist(owner_id)
        return out

    @app.delete("/api/wishlists/items/{item_id}/claim")
    async def unclaim_wishlist_item(item_id: int, request: Request) -> dict:
        with get_session() as session:
            caller = _require_caller(request, session)
            item = session.get(WatchItem, item_id)
            if not item:
                raise HTTPException(status_code=404, detail="Wishlist item not found")
            if item.user_id == caller.id:
                raise HTTPException(status_code=403, detail="Forbidden for item owner")
            existing = session.scalar(
                select(WishlistClaim).where(WishlistClaim.watch_item_id == item.id)
            )
            if not existing:
                return {"is_claimed": False, "claim_status": "Available", "claimed_by_me": False}
            if existing.claimed_by_user_id != caller.id:
                raise HTTPException(status_code=403, detail="Only the buyer who claimed can unclaim")
            owner_id = item.user_id
            session.delete(existing)
            session.flush()
        await _safe_sync_public_wishlist(owner_id)
        return {"is_claimed": False, "claim_status": "Available", "claimed_by_me": False}

    def _serialize_gift_list(gl: GiftList, item_count: int = 0, viewer_id: Optional[int] = None) -> dict:
        worker_base = (cfg.cf_wishlist_worker_url or "").strip().rstrip("/")
        return {
            "id": gl.id,
            "name": gl.name,
            "recipient_name": gl.recipient_name,
            "public_token": gl.public_token,
            "allow_claim": bool(gl.allow_claim),
            "is_unified": bool(getattr(gl, "is_unified", False)),
            "is_owner": viewer_id is None or gl.owner_user_id == viewer_id,
            "collaborator_user_ids": sorted(
                c.user_id for c in (getattr(gl, "collaborators", None) or [])
            ),
            "share_url": f"{worker_base}/?s={gl.public_token}" if (worker_base and gl.public_token) else "",
            "item_count": item_count,
        }

    def _gift_list_item_counts(session, accessible_owner_ids: set[int]) -> Dict[int, int]:
        if not accessible_owner_ids:
            return {-1: 0}
        items = session.scalars(
            select(WatchItem)
            .where(
                WatchItem.status != "archived",
                (WatchItem.gift_list_id.is_not(None) | WatchItem.gift_list_memberships.any()),
            )
            .options(selectinload(WatchItem.gift_list_memberships))
        ).all()
        counts: Dict[int, int] = {}
        total_gift_items = 0
        for it in items:
            gids = {m.gift_list_id for m in (it.gift_list_memberships or [])}
            if it.gift_list_id is not None:
                gids.add(it.gift_list_id)
            if gids:
                total_gift_items += 1
            for gid in gids:
                counts[gid] = counts.get(gid, 0) + 1
        counts[-1] = total_gift_items
        return counts

    @app.get("/api/gift-lists")
    def list_gift_lists(request: Request) -> list:
        with get_session() as session:
            caller = _require_caller(request, session)
            rows = session.scalars(
                select(GiftList)
                .where(
                    (GiftList.owner_user_id == caller.id)
                    | GiftList.collaborators.any(GiftListCollaborator.user_id == caller.id)
                )
                .options(selectinload(GiftList.collaborators))
                .order_by(GiftList.name.asc(), GiftList.id.asc())
            ).all()
            counts = _gift_list_item_counts(session, {gl.owner_user_id for gl in rows} | {caller.id})
            return [
                _serialize_gift_list(
                    gl,
                    counts.get(-1, 0) if getattr(gl, "is_unified", False) else counts.get(gl.id, 0),
                    viewer_id=caller.id,
                )
                for gl in rows
            ]

    @app.post("/api/gift-lists")
    async def create_gift_list(body: GiftListCreateRequest, request: Request) -> dict:
        name = body.name.strip()
        recipient = body.recipient_name.strip() or name
        if not name:
            raise HTTPException(status_code=400, detail="List name is required")
        with get_session() as session:
            caller = _require_caller(request, session)
            gl = GiftList(
                owner_user_id=caller.id,
                name=name[:120],
                recipient_name=recipient[:120],
                public_token=secrets.token_urlsafe(16),
                allow_claim=bool(body.allow_claim),
                is_unified=bool(body.is_unified),
            )
            session.add(gl)
            session.flush()
            counts = _gift_list_item_counts(session, {caller.id})
            out = _serialize_gift_list(
                gl, counts.get(-1, 0) if gl.is_unified else 0, viewer_id=caller.id
            )
            gl_id = gl.id
        await _safe_sync_gift_list(gl_id)
        return out

    @app.patch("/api/gift-lists/{list_id}")
    async def patch_gift_list(list_id: int, body: GiftListPatchRequest, request: Request) -> dict:
        old_token = ""
        with get_session() as session:
            caller = _require_caller(request, session)
            gl = session.scalar(
                select(GiftList)
                .where(GiftList.id == list_id)
                .options(selectinload(GiftList.collaborators))
            )
            if not gl:
                raise HTTPException(status_code=404, detail="Gift list not found")
            collab_ids = {c.user_id for c in (gl.collaborators or [])}
            is_owner_or_admin = gl.owner_user_id == caller.id or caller.is_admin
            if not is_owner_or_admin and caller.id not in collab_ids:
                raise HTTPException(status_code=404, detail="Gift list not found")
            if body.collaborator_user_ids is not None:
                if not is_owner_or_admin:
                    raise HTTPException(status_code=403, detail="Only the list owner can manage collaborators")
                wanted_ids = {int(uid) for uid in body.collaborator_user_ids if int(uid) != gl.owner_user_id}
                for c in list(gl.collaborators or []):
                    if c.user_id not in wanted_ids:
                        session.delete(c)
                cur_ids = {c.user_id for c in (gl.collaborators or [])}
                for uid in sorted(wanted_ids - cur_ids):
                    if session.get(User, uid):
                        session.add(GiftListCollaborator(gift_list_id=gl.id, user_id=uid))
            if body.name is not None:
                clean = body.name.strip()
                if not clean:
                    raise HTTPException(status_code=400, detail="List name cannot be empty")
                gl.name = clean[:120]
            if body.recipient_name is not None:
                clean_r = body.recipient_name.strip()
                if not clean_r:
                    raise HTTPException(status_code=400, detail="Recipient name cannot be empty")
                gl.recipient_name = clean_r[:120]
            if body.allow_claim is not None:
                gl.allow_claim = bool(body.allow_claim)
            if body.is_unified is not None:
                gl.is_unified = bool(body.is_unified)
            if body.regenerate_token:
                old_token = gl.public_token
                gl.public_token = secrets.token_urlsafe(16)
            gl.updated_at = utcnow()
            session.flush()
            session.refresh(gl)
            counts = _gift_list_item_counts(session, {gl.owner_user_id})
            out = _serialize_gift_list(
                gl,
                counts.get(-1, 0) if gl.is_unified else counts.get(gl.id, 0),
                viewer_id=caller.id,
            )
        if old_token:
            try:
                await delete_public_wishlist_snapshot(old_token, cfg)
            except Exception:
                pass
        await _safe_sync_gift_list(list_id)
        return out

    @app.delete("/api/gift-lists/{list_id}")
    async def delete_gift_list(list_id: int, request: Request) -> dict:
        old_token = ""
        with get_session() as session:
            caller = _require_caller(request, session)
            gl = session.get(GiftList, list_id)
            if not gl or (gl.owner_user_id != caller.id and not caller.is_admin):
                raise HTTPException(status_code=404, detail="Gift list not found")
            old_token = gl.public_token
            assigned = session.scalars(
                select(WatchItem).where(WatchItem.gift_list_id == gl.id)
            ).all()
            for it in assigned:
                it.gift_list_id = None
            session.delete(gl)
        if old_token:
            try:
                await delete_public_wishlist_snapshot(old_token, cfg)
            except Exception:
                pass
        return {"deleted": True, "id": list_id}

    @app.get("/api/events")
    async def sse_events(request: Request):
        with get_session() as session:
            _require_caller(request, session)

        async def event_stream():
            last_sig = ""
            while True:
                if await request.is_disconnected():
                    break
                with get_session() as session:
                    max_upd = session.scalar(select(func.max(WatchItem.updated_at)))
                    cnt = session.scalar(select(func.count(WatchItem.id))) or 0
                    queued = (
                        session.scalar(
                            select(func.count(WatchItem.id)).where(
                                WatchItem.research_status.in_(("queued", "researching"))
                            )
                        )
                        or 0
                    )
                    hermes_run = session.scalar(select(func.max(HermesActivity.id))) or 0
                sig = f"{max_upd}|{cnt}|{queued}|{hermes_run}"
                if sig != last_sig:
                    last_sig = sig
                    yield f"event: sync\ndata: {json.dumps({'queued': int(queued), 'count': int(cnt)})}\n\n"
                await asyncio.sleep(2.0)

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/providers")
    def get_providers(request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            usages = session.scalars(select(ApiUsageLog)).all()
            usage_rows = [
                {
                    "provider": u.provider,
                    "period_month": u.period_month,
                    "calls_count": u.calls_count,
                    "estimated_cost_usd": u.estimated_cost_usd,
                }
                for u in usages
            ]
        return {"providers": list_providers(cfg), "usage": usage_rows}

    @app.get("/api/provider-gaps")
    def get_provider_gaps(request: Request) -> List[dict]:
        with get_session() as session:
            _require_caller(request, session)
            gaps = session.scalars(
                select(ProviderGap).order_by(ProviderGap.occurrences.desc())
            ).all()
            return [
                {
                    "id": g.id,
                    "domain": g.domain,
                    "retailer_name": g.retailer_name,
                    "recommended_by": g.recommended_by,
                    "reason": g.reason,
                    "sample_item": g.sample_item,
                    "status": g.status,
                    "occurrences": g.occurrences,
                    "first_seen_at": g.first_seen_at.isoformat() if g.first_seen_at else None,
                    "last_seen_at": g.last_seen_at.isoformat() if g.last_seen_at else None,
                }
                for g in gaps
            ]

    @app.patch("/api/provider-gaps/{gap_id}")
    def patch_provider_gap(gap_id: int, body: ProviderGapPatchRequest, request: Request) -> dict:
        allowed = {"open", "resolved", "waf_blocked"}
        new_status = body.status.strip().lower()
        if new_status not in allowed:
            raise HTTPException(status_code=400, detail=f"status must be one of {sorted(allowed)}")
        with get_session() as session:
            _require_admin(request, session)
            gap = session.get(ProviderGap, gap_id)
            if not gap:
                raise HTTPException(status_code=404, detail="Provider gap not found")
            gap.status = new_status
            if body.reason is not None:
                gap.reason = body.reason[:500]
            gap.last_seen_at = utcnow()
            session.flush()
            return {
                "id": gap.id,
                "domain": gap.domain,
                "status": gap.status,
                "reason": gap.reason,
            }

    @app.get("/api/hermes/status")
    def get_hermes_status(request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            return build_hermes_status_payload(session)

    @app.post("/api/hermes/activity")
    def post_hermes_activity(body: HermesActivityRequest) -> dict:
        now_dt = utcnow()
        op = body.operation.strip().lower().replace(" ", "_")[:64]
        st = body.status.strip().lower()[:32]
        with get_session() as session:
            if body.activity_id is not None and st in ("completed", "failed", "idle"):
                row = session.get(HermesActivity, body.activity_id)
                if row:
                    row.status = "completed" if st == "idle" else st
                    row.finished_at = now_dt
                    if body.detail:
                        row.detail = body.detail[:1000]
                    row.duration_seconds = (
                        round(body.duration_seconds, 1)
                        if body.duration_seconds is not None
                        else max(0.0, round((now_dt - row.started_at).total_seconds(), 1))
                    )
                    session.flush()
                return build_hermes_status_payload(session)

            if st in ("idle", "completed", "failed"):
                open_rows = session.scalars(
                    select(HermesActivity).where(HermesActivity.status == "running")
                ).all()
                matched_open = None
                for r in open_rows:
                    if st != "idle" and r.operation == op and matched_open is None:
                        matched_open = r
                    r.status = "completed" if st == "idle" else st
                    r.finished_at = now_dt
                    r.duration_seconds = (
                        round(body.duration_seconds, 1)
                        if (body.duration_seconds is not None and r is matched_open)
                        else max(0.0, round((now_dt - r.started_at).total_seconds(), 1))
                    )
                    if r is matched_open and body.detail:
                        r.detail = body.detail[:1000]
                if st in ("completed", "failed") and matched_open is None:
                    session.add(
                        HermesActivity(
                            operation=op,
                            status=st,
                            detail=body.detail[:1000],
                            target_domain=body.target_domain[:160],
                            watch_item_id=body.watch_item_id,
                            started_at=now_dt,
                            finished_at=now_dt,
                            duration_seconds=round(body.duration_seconds or 0.0, 1),
                        )
                    )
                session.flush()
                return build_hermes_status_payload(session)

            for stale in session.scalars(
                select(HermesActivity).where(HermesActivity.status == "running")
            ).all():
                stale.status = "completed"
                stale.finished_at = now_dt
                stale.duration_seconds = max(
                    0.0, round((now_dt - stale.started_at).total_seconds(), 1)
                )
            act = HermesActivity(
                operation=op,
                status="running",
                detail=body.detail[:1000],
                target_domain=body.target_domain[:160],
                watch_item_id=body.watch_item_id,
                started_at=now_dt,
            )
            session.add(act)
            session.flush()
            payload = build_hermes_status_payload(session)
            payload["activity_id"] = act.id
            return payload

    @app.get("/api/stats")
    def get_stats(request: Request) -> dict:
        with get_session() as session:
            _require_caller(request, session)
            watches_total = session.scalar(select(func.count(WatchItem.id))) or 0
            watches_active = (
                session.scalar(
                    select(func.count(WatchItem.id)).where(WatchItem.status == "active")
                )
                or 0
            )
            listings_total = session.scalar(select(func.count(Listing.id))) or 0
            alerts_sent = (
                session.scalar(
                    select(func.count(Listing.id)).where(Listing.state == "notified")
                )
                or 0
            )
            gaps_open = (
                session.scalar(
                    select(func.count(ProviderGap.id)).where(ProviderGap.status == "open")
                )
                or 0
            )
        return {
            "watches_total": int(watches_total),
            "watches_active": int(watches_active),
            "listings_total": int(listings_total),
            "alerts_sent": int(alerts_sent),
            "open_provider_gaps": int(gaps_open),
        }

    @app.post("/api/admin/validate")
    def post_admin_validate(request: Request) -> dict:
        with get_session() as session:
            _require_admin(request, session)
        return run_full_validation(cfg, include_live_audit=True)

    return app

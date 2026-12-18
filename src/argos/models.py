"""SQLAlchemy ORM models for Argos."""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    """Return naive UTC datetime compatible across SQLite and PostgreSQL."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    """Base ORM class."""


class AppSetting(Base):
    """Key-value store for installation secrets (e.g. session HMAC secret)."""

    __tablename__ = "app_settings"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class User(Base):
    """Family/friend account with independent watches, API token, wishlist settings, and locale."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    email: Mapped[Optional[str]] = mapped_column(String(255), unique=True, nullable=True, index=True)
    display_name: Mapped[str] = mapped_column(String(120), nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, default="", nullable=False)
    api_token: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    home_postal: Mapped[str] = mapped_column(String(24), default="", nullable=False)
    home_city: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    home_lat: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    home_lon: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    craigslist_site: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    facebook_city_slug: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    locale_configured: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    telegram_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    pushover_user_key: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    pushover_api_token: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    pushover_device: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    default_wishlist_visibility: Mapped[str] = mapped_column(
        String(32), default="private", nullable=False
    )
    public_wishlist_token: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    public_wishlist_allow_claim: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    watch_items: Mapped[List["WatchItem"]] = relationship(back_populates="owner")
    recovery_codes: Mapped[List["RecoveryCode"]] = relationship(
        back_populates="user", cascade="all, delete-orphan"
    )


class InviteLink(Base):
    """Admin-issued invite token enabling friends and family self-registration."""

    __tablename__ = "invite_links"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    label: Mapped[str] = mapped_column(String(120), default="", nullable=False)
    invited_email: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    role_is_admin: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    max_uses: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    uses_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class RecoveryCode(Base):
    """One-time hashed recovery codes for email-free user self-service password reset."""

    __tablename__ = "recovery_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    code_hash: Mapped[str] = mapped_column(Text, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    user: Mapped[User] = relationship(back_populates="recovery_codes")


class PasswordResetToken(Base):
    """Admin-generated short-lived single-use password reset token (email-free fallback)."""

    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    token_hash: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    created_by_user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WishlistShare(Base):
    """Owner-level trusted viewer grants ('My Wishlist Circle')."""

    __tablename__ = "wishlist_shares"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "viewer_user_id", name="uq_wishlist_owner_viewer"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    viewer_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class WatchItem(Base):
    """An inducted item or bundle watched across secondhand, retail, and optional wishlists."""

    __tablename__ = "watch_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    raw_request: Mapped[str] = mapped_column(Text, nullable=False)
    category: Mapped[str] = mapped_column(String(100), default="general", nullable=False)

    search_queries: Mapped[List[str]] = mapped_column(JSON, default=list, nullable=False)
    required_tokens: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    negative_keywords: Mapped[List[str]] = mapped_column(JSON, default=list, nullable=False)
    bundle_components: Mapped[List[Dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )

    retail_baseline_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    new_deal_target_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    used_deal_target_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    deal_likelihood: Mapped[str] = mapped_column(Text, default="", nullable=False)

    trusted_retailers: Mapped[List[Dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    active_providers: Mapped[List[str]] = mapped_column(JSON, default=list, nullable=False)
    radius_miles: Mapped[int] = mapped_column(Integer, default=20, nullable=False)
    is_hot: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    watch_mode: Mapped[str] = mapped_column(String(32), default="deal", nullable=False)
    watch_url: Mapped[str] = mapped_column(Text, default="", nullable=False)
    last_stock_state: Mapped[str] = mapped_column(String(32), default="unknown", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending_approval", nullable=False)
    research_status: Mapped[str] = mapped_column(String(32), default="ready", nullable=False)
    research_error: Mapped[str] = mapped_column(Text, default="", nullable=False)

    is_wishlisted: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    wishlist_visibility: Mapped[str] = mapped_column(String(32), default="private", nullable=False)
    wishlist_notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    gift_list_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("gift_lists.id", ondelete="SET NULL"), nullable=True, index=True
    )
    pinned_url: Mapped[str] = mapped_column(Text, default="", nullable=False)
    variant_specs: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    structured_spec: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    # Only accept marketplace listings located in the US, Canada, or Mexico (eBay itemLocation).
    north_america_only: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Keep at most N active/notified deals per watch (0 = unlimited); weaker deals are quiesced_outcompeted.
    max_active_deals: Mapped[int] = mapped_column(Integer, default=5, nullable=False)

    induction_summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    image_url: Mapped[str] = mapped_column(Text, default="", nullable=False)
    image_data: Mapped[Optional[bytes]] = mapped_column(LargeBinary, nullable=True)
    image_mime: Mapped[str] = mapped_column(String(64), default="", nullable=False)

    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    owner: Mapped[Optional["User"]] = relationship(back_populates="watch_items")
    benchmarks: Mapped[List["PriceBenchmark"]] = relationship(
        back_populates="watch_item", cascade="all, delete-orphan"
    )
    listings: Mapped[List["Listing"]] = relationship(
        back_populates="watch_item", cascade="all, delete-orphan"
    )
    run_states: Mapped[List["ProviderRunState"]] = relationship(
        back_populates="watch_item", cascade="all, delete-orphan"
    )
    item_shares: Mapped[List["WatchItemShare"]] = relationship(
        back_populates="watch_item", cascade="all, delete-orphan"
    )
    claim: Mapped[Optional["WishlistClaim"]] = relationship(
        back_populates="watch_item", cascade="all, delete-orphan", uselist=False
    )
    gift_list: Mapped[Optional["GiftList"]] = relationship(back_populates="items")
    gift_list_memberships: Mapped[List["WatchItemGiftList"]] = relationship(
        back_populates="watch_item", cascade="all, delete-orphan"
    )


class GiftList(Base):
    """Separate secret gift wishlist for someone else (e.g. a child) with its own Cloudflare link."""

    __tablename__ = "gift_lists"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    owner_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    recipient_name: Mapped[str] = mapped_column(String(120), nullable=False)
    public_token: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    allow_claim: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    is_unified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )

    items: Mapped[List["WatchItem"]] = relationship(back_populates="gift_list")
    memberships: Mapped[List["WatchItemGiftList"]] = relationship(
        back_populates="gift_list", cascade="all, delete-orphan"
    )
    collaborators: Mapped[List["GiftListCollaborator"]] = relationship(
        back_populates="gift_list", cascade="all, delete-orphan"
    )


class GiftListCollaborator(Base):
    """Co-manager grant allowing another user (e.g. spouse) to view and manage a GiftList."""

    __tablename__ = "gift_list_collaborators"
    __table_args__ = (
        UniqueConstraint("gift_list_id", "user_id", name="uq_gift_list_collaborator"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    gift_list_id: Mapped[int] = mapped_column(
        ForeignKey("gift_lists.id", ondelete="CASCADE"), nullable=False, index=True
    )
    user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    gift_list: Mapped[GiftList] = relationship(back_populates="collaborators")


class WatchItemGiftList(Base):
    """Many-to-many assignment allowing a WatchItem to be flagged for one or more recipients."""

    __tablename__ = "watch_item_gift_lists"
    __table_args__ = (
        UniqueConstraint("watch_item_id", "gift_list_id", name="uq_watch_item_gift_list"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    gift_list_id: Mapped[int] = mapped_column(
        ForeignKey("gift_lists.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    watch_item: Mapped[WatchItem] = relationship(back_populates="gift_list_memberships")
    gift_list: Mapped[GiftList] = relationship(back_populates="memberships")


class WatchItemShare(Base):
    """Per-item wishlist viewer grants when wishlist_visibility == 'selected_users'."""

    __tablename__ = "watch_item_shares"
    __table_args__ = (
        UniqueConstraint("watch_item_id", "viewer_user_id", name="uq_item_share_viewer"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    viewer_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    watch_item: Mapped[WatchItem] = relationship(back_populates="item_shares")


class WishlistClaim(Base):
    """Anonymous gift-purchase claim invisible to the item owner."""

    __tablename__ = "wishlist_claims"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), unique=True, nullable=False, index=True
    )
    claimed_by_user_id: Mapped[int] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True
    )
    note: Mapped[str] = mapped_column(Text, default="", nullable=False)
    claimed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    watch_item: Mapped[WatchItem] = relationship(back_populates="claim")


class PriceBenchmark(Base):
    """Historical or observed price benchmark captured during induction or scans."""

    __tablename__ = "price_benchmarks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    source: Mapped[str] = mapped_column(String(100), nullable=False)
    market_type: Mapped[str] = mapped_column(String(32), default="new", nullable=False)
    price_usd: Mapped[float] = mapped_column(Float, nullable=False)
    shipping_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    url: Mapped[str] = mapped_column(Text, default="", nullable=False)
    title: Mapped[str] = mapped_column(Text, default="", nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    watch_item: Mapped[WatchItem] = relationship(back_populates="benchmarks")


class Listing(Base):
    """A deduplicated candidate listing discovered by a provider."""

    __tablename__ = "listings"
    __table_args__ = (
        UniqueConstraint(
            "watch_item_id", "provider", "external_id", name="uq_listing_item_provider_ext"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)

    price_usd: Mapped[float] = mapped_column(Float, nullable=False)
    shipping_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    landed_cost_usd: Mapped[float] = mapped_column(Float, nullable=False)

    condition: Mapped[str] = mapped_column(String(64), default="unknown", nullable=False)
    location_text: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    distance_miles: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    image_url: Mapped[str] = mapped_column(Text, default="", nullable=False)

    matched_bundle: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    matched_bundle_names: Mapped[List[str]] = mapped_column(JSON, default=list, nullable=False)

    deal_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    deal_reason: Mapped[str] = mapped_column(Text, default="", nullable=False)

    state: Mapped[str] = mapped_column(String(32), default="new", nullable=False, index=True)
    is_viable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    last_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    verification_status: Mapped[str] = mapped_column(
        String(32), default="unverified", nullable=False
    )
    score_breakdown: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    last_notified_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    snooze_until: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    telegram_message_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    watch_item: Mapped[WatchItem] = relationship(back_populates="listings")
    feedback_events: Mapped[List["FeedbackEvent"]] = relationship(
        back_populates="listing", cascade="all, delete-orphan"
    )


class FeedbackEvent(Base):
    """User quiesce or purchase feedback recorded from Telegram, Web UI, or API."""

    __tablename__ = "feedback_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    listing_id: Mapped[int] = mapped_column(
        ForeignKey("listings.id", ondelete="CASCADE"), nullable=False, index=True
    )
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    notes: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    listing: Mapped[Listing] = relationship(back_populates="feedback_events")


class ProviderGap(Base):
    """Recommended or bot-blocked retailer without an automated dedicated scraper."""

    __tablename__ = "provider_gaps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    domain: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    retailer_name: Mapped[str] = mapped_column(String(255), nullable=False)
    recommended_by: Mapped[str] = mapped_column(String(128), default="research", nullable=False)
    reason: Mapped[str] = mapped_column(Text, default="", nullable=False)
    sample_item: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="open", nullable=False)
    occurrences: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    first_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class ProviderRunState(Base):
    """Tracks per-item per-provider check cadence and last execution status."""

    __tablename__ = "provider_run_state"
    __table_args__ = (
        UniqueConstraint("watch_item_id", "provider", name="uq_run_state_item_provider"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    watch_item_id: Mapped[int] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=False, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    last_run_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    last_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    items_found: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    new_alerts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    watch_item: Mapped[WatchItem] = relationship(back_populates="run_states")


class ApiUsageLog(Base):
    """Monthly metered API usage and spend guardrail tracking."""

    __tablename__ = "api_usage_log"
    __table_args__ = (
        UniqueConstraint("provider", "period_month", name="uq_usage_provider_month"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    period_month: Mapped[str] = mapped_column(String(7), nullable=False)
    calls_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    estimated_cost_usd: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class HermesActivity(Base):
    """Tracks live and historical Hermes agent operations for Argos."""

    __tablename__ = "hermes_activities"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation: Mapped[str] = mapped_column(String(64), default="idle", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False)
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False)
    target_domain: Mapped[str] = mapped_column(String(160), default="", nullable=False)
    watch_item_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)


class SpecCache(Base):
    """Cached structured product specs and baseline research for recurring watch queries."""

    __tablename__ = "spec_cache"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    cache_key: Mapped[str] = mapped_column(String(128), unique=True, nullable=False, index=True)
    normalized_query: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(100), default="general", nullable=False)
    structured_spec: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    retail_baseline_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    trusted_retailers: Mapped[List[Dict[str, Any]]] = mapped_column(
        JSON, default=list, nullable=False
    )
    active_providers: Mapped[List[str]] = mapped_column(JSON, default=list, nullable=False)
    hit_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, default=utcnow, onupdate=utcnow, nullable=False
    )


class JobQueue(Base):
    """Postgres-backed persistent job queue for split HTTP, Browser, and AI workers."""

    __tablename__ = "job_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    queue: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    job_type: Mapped[str] = mapped_column(String(64), nullable=False)
    watch_item_id: Mapped[Optional[int]] = mapped_column(
        ForeignKey("watch_items.id", ondelete="CASCADE"), nullable=True, index=True
    )
    provider: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    payload: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False, index=True)
    priority: Mapped[int] = mapped_column(Integer, default=10, nullable=False)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_attempts: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    worker_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    last_error: Mapped[str] = mapped_column(Text, default="", nullable=False)
    run_after: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False, index=True)
    locked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

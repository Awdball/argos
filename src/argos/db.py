"""Database engine, session helpers, and schema initialization."""

import hashlib
import hmac
import secrets
from contextlib import contextmanager
from typing import Iterator, Optional

from sqlalchemy import Engine, create_engine, inspect, select, text
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from argos.config import get_settings
from argos.models import Base, User, WatchItem

_engine: Optional[Engine] = None
_session_factory: Optional[sessionmaker[Session]] = None


def configure_db(database_url: Optional[str] = None) -> Engine:
    """Create and bind the SQLAlchemy engine and session factory."""
    global _engine, _session_factory
    url = database_url or get_settings().database_url
    kwargs: dict = {"pool_pre_ping": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
        if url in ("sqlite://", "sqlite:///:memory:"):
            kwargs["poolclass"] = StaticPool
    _engine = create_engine(url, **kwargs)
    _session_factory = sessionmaker(bind=_engine, expire_on_commit=False, autoflush=False)
    return _engine


def get_engine() -> Engine:
    """Return the active SQLAlchemy engine, configuring defaults if needed."""
    if _engine is None:
        return configure_db()
    return _engine


def ensure_schema_migrations(engine: Engine) -> None:
    """Apply lightweight idempotent column migrations for existing tables."""
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    if "watch_items" not in tables:
        return

    cols = {col["name"] for col in inspector.get_columns("watch_items")}
    binary_type = "BYTEA" if engine.dialect.name == "postgresql" else "BLOB"
    bool_false = "FALSE" if engine.dialect.name == "postgresql" else "0"
    bool_true = "TRUE" if engine.dialect.name == "postgresql" else "1"
    statements = []

    if "image_url" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN image_url TEXT NOT NULL DEFAULT ''")
    if "image_data" not in cols:
        statements.append(f"ALTER TABLE watch_items ADD COLUMN image_data {binary_type}")
    if "image_mime" not in cols:
        statements.append(
            "ALTER TABLE watch_items ADD COLUMN image_mime VARCHAR(64) NOT NULL DEFAULT ''"
        )
    if "user_id" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN user_id INTEGER")
    if "watch_mode" not in cols:
        statements.append(
            "ALTER TABLE watch_items ADD COLUMN watch_mode VARCHAR(32) NOT NULL DEFAULT 'deal'"
        )
    if "watch_url" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN watch_url TEXT NOT NULL DEFAULT ''")
    if "last_stock_state" not in cols:
        statements.append(
            "ALTER TABLE watch_items ADD COLUMN last_stock_state VARCHAR(32) NOT NULL DEFAULT 'unknown'"
        )
    if "research_status" not in cols:
        statements.append(
            "ALTER TABLE watch_items ADD COLUMN research_status VARCHAR(32) NOT NULL DEFAULT 'ready'"
        )
    if "research_error" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN research_error TEXT NOT NULL DEFAULT ''")
    if "is_wishlisted" not in cols:
        statements.append(
            f"ALTER TABLE watch_items ADD COLUMN is_wishlisted BOOLEAN NOT NULL DEFAULT {bool_false}"
        )
    if "wishlist_visibility" not in cols:
        statements.append(
            "ALTER TABLE watch_items ADD COLUMN wishlist_visibility VARCHAR(32) NOT NULL DEFAULT 'private'"
        )
    if "wishlist_notes" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN wishlist_notes TEXT NOT NULL DEFAULT ''")
    if "gift_list_id" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN gift_list_id INTEGER")
    json_type = "JSON" if engine.dialect.name == "postgresql" else "TEXT"
    if "pinned_url" not in cols:
        statements.append("ALTER TABLE watch_items ADD COLUMN pinned_url TEXT NOT NULL DEFAULT ''")
    if "variant_specs" not in cols:
        statements.append(f"ALTER TABLE watch_items ADD COLUMN variant_specs {json_type} NOT NULL DEFAULT '{{}}'")
    if "structured_spec" not in cols:
        statements.append(f"ALTER TABLE watch_items ADD COLUMN structured_spec {json_type} NOT NULL DEFAULT '{{}}'")

    if "listings" in tables:
        lcols = {col["name"] for col in inspector.get_columns("listings")}
        if "is_viable" not in lcols:
            statements.append(
                f"ALTER TABLE listings ADD COLUMN is_viable BOOLEAN NOT NULL DEFAULT {bool_true}"
            )
        if "last_verified_at" not in lcols:
            statements.append("ALTER TABLE listings ADD COLUMN last_verified_at TIMESTAMP")
        if "verification_status" not in lcols:
            statements.append(
                "ALTER TABLE listings ADD COLUMN verification_status VARCHAR(32) NOT NULL DEFAULT 'unverified'"
            )
        if "score_breakdown" not in lcols:
            statements.append(
                f"ALTER TABLE listings ADD COLUMN score_breakdown {json_type} NOT NULL DEFAULT '{{}}'"
            )

    if "north_america_only" not in cols:
        statements.append(
            f"ALTER TABLE watch_items ADD COLUMN north_america_only BOOLEAN NOT NULL DEFAULT {bool_true}"
        )
    if "max_active_deals" not in cols:
        statements.append(
            "ALTER TABLE watch_items ADD COLUMN max_active_deals INTEGER NOT NULL DEFAULT 5"
        )
    if "users" in tables:
        ucols = {col["name"] for col in inspector.get_columns("users")}
        if "default_wishlist_visibility" not in ucols:
            statements.append(
                "ALTER TABLE users ADD COLUMN default_wishlist_visibility VARCHAR(32) NOT NULL DEFAULT 'private'"
            )
        if "email" not in ucols:
            statements.append("ALTER TABLE users ADD COLUMN email VARCHAR(255)")
            statements.append("CREATE UNIQUE INDEX IF NOT EXISTS ix_users_email ON users (email)")
        if "home_city" not in ucols:
            statements.append("ALTER TABLE users ADD COLUMN home_city VARCHAR(120) NOT NULL DEFAULT ''")
        if "locale_configured" not in ucols:
            statements.append(
                f"ALTER TABLE users ADD COLUMN locale_configured BOOLEAN NOT NULL DEFAULT {bool_true}"
            )
        if "pushover_user_key" not in ucols:
            statements.append("ALTER TABLE users ADD COLUMN pushover_user_key VARCHAR(64) NOT NULL DEFAULT ''")
        if "pushover_api_token" not in ucols:
            statements.append("ALTER TABLE users ADD COLUMN pushover_api_token VARCHAR(64) NOT NULL DEFAULT ''")
        if "public_wishlist_token" not in ucols:
            statements.append("ALTER TABLE users ADD COLUMN public_wishlist_token VARCHAR(64) NOT NULL DEFAULT ''")
        if "public_wishlist_allow_claim" not in ucols:
            statements.append(f"ALTER TABLE users ADD COLUMN public_wishlist_allow_claim BOOLEAN NOT NULL DEFAULT {bool_true}")
        if "pushover_device" not in ucols:
            statements.append("ALTER TABLE users ADD COLUMN pushover_device VARCHAR(64) NOT NULL DEFAULT ''")
        if engine.dialect.name == "postgresql":
            statements.append("ALTER TABLE users ALTER COLUMN telegram_chat_id TYPE BIGINT")

    if "invite_links" in tables:
        icols = {col["name"] for col in inspector.get_columns("invite_links")}
        if "invited_email" not in icols:
            statements.append("ALTER TABLE invite_links ADD COLUMN invited_email VARCHAR(255)")
    if "gift_lists" in tables:
        glcols = {col["name"] for col in inspector.get_columns("gift_lists")}
        if "is_unified" not in glcols:
            statements.append(
                f"ALTER TABLE gift_lists ADD COLUMN is_unified BOOLEAN NOT NULL DEFAULT {bool_false}"
            )
    if statements:
        with engine.begin() as conn:
            for stmt in statements:
                conn.execute(text(stmt))


def hash_password(password: str) -> str:
    """Hash a user password or recovery code using stdlib scrypt with random salt."""
    if not password:
        return ""
    salt = secrets.token_hex(16)
    dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1)
    return f"scrypt${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    """Verify a password or recovery code against a stored scrypt hash."""
    if not stored or not password or not stored.startswith("scrypt$"):
        return False
    try:
        _, salt, hex_dk = stored.split("$", 2)
        dk = hashlib.scrypt(password.encode("utf-8"), salt=salt.encode("utf-8"), n=16384, r=8, p=1)
        return hmac.compare_digest(dk.hex(), hex_dk)
    except Exception:
        return False


def ensure_default_admin(session: Session) -> User:
    """Ensure a primary family/admin account exists and owns unowned watches."""
    existing = session.scalars(select(User).order_by(User.id.asc())).first()
    if existing:
        unowned = session.scalars(select(WatchItem).where(WatchItem.user_id.is_(None))).all()
        for w in unowned:
            w.user_id = existing.id
        return existing

    settings = get_settings()
    admin = User(
        username="reed",
        display_name="Reed (Default)",
        password_hash="",
        api_token=f"argos_{secrets.token_urlsafe(24)}",
        is_admin=True,
        home_postal=settings.home_postal,
        home_lat=settings.home_lat,
        home_lon=settings.home_lon,
        craigslist_site=settings.craigslist_site,
        facebook_city_slug=settings.facebook_city_slug,
        locale_configured=True,
        telegram_chat_id=settings.telegram_chat_id,
    )
    session.add(admin)
    session.flush()
    unowned = session.scalars(select(WatchItem).where(WatchItem.user_id.is_(None))).all()
    for w in unowned:
        w.user_id = admin.id
    return admin


def init_db(database_url: Optional[str] = None) -> None:
    """Create tables if missing, migrate columns, and seed default owner."""
    engine = configure_db(database_url) if database_url else get_engine()
    Base.metadata.create_all(engine)
    ensure_schema_migrations(engine)
    with get_session() as session:
        ensure_default_admin(session)


@contextmanager
def get_session() -> Iterator[Session]:
    """Provide a transactional SQLAlchemy session scope."""
    if _session_factory is None:
        configure_db()
    assert _session_factory is not None
    session = _session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def check_db_health() -> bool:
    """Execute a lightweight connectivity probe against the database."""
    engine = get_engine()
    with engine.connect() as conn:
        conn.execute(text("SELECT 1"))
    return True

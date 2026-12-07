"""Session cookies, invite links, email-free password recovery, and wishlist access helpers."""

import base64
from datetime import timedelta, timezone
import hashlib
import hmac
import json
import secrets
from typing import Iterable, List, Optional, Set, Tuple

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from argos.config import Settings
from argos.db import hash_password, verify_password
from argos.models import (
    AppSetting,
    InviteLink,
    PasswordResetToken,
    RecoveryCode,
    User,
    WatchItem,
    WatchItemShare,
    WishlistClaim,
    WishlistShare,
    utcnow,
)

SESSION_COOKIE_NAME = "argos_session"
VALID_WISHLIST_VISIBILITIES = ("private", "circle", "selected_users", "all_users")


def hash_token(raw_token: str) -> str:
    """Return a SHA-256 hex digest for an invite or reset token."""
    return hashlib.sha256(raw_token.strip().encode("utf-8")).hexdigest()


def normalize_recovery_code(code: str) -> str:
    """Normalize a user-typed recovery code (case-insensitive, ignoring hyphens/spaces)."""
    cleaned = "".join(ch for ch in (code or "").upper() if ch.isalnum())
    return cleaned


def get_session_secret(session: Session, settings: Settings) -> str:
    """Return configured session signing secret or lazily persist one in app_settings."""
    if settings.argos_session_secret:
        return settings.argos_session_secret
    row = session.get(AppSetting, "session_secret")
    if row and row.value:
        return row.value
    generated = secrets.token_urlsafe(48)
    session.add(AppSetting(key="session_secret", value=generated))
    session.flush()
    return generated


def sign_session_cookie(user_id: int, secret: str, max_age_days: int = 14) -> str:
    """Sign a compact HMAC-SHA256 browser session cookie payload."""
    exp_ts = int((utcnow() + timedelta(days=max_age_days)).timestamp())
    payload = json.dumps({"uid": user_id, "exp": exp_ts}, separators=(",", ":")).encode("utf-8")
    b64 = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_cookie(token: str, secret: str) -> Optional[int]:
    """Verify session cookie signature and expiry; return user_id or None."""
    if not token or "." not in token:
        return None
    try:
        b64, sig = token.split(".", 1)
        expected = hmac.new(
            secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(sig, expected):
            return None
        padded = b64 + "=" * (-len(b64) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        uid = int(data["uid"])
        exp = int(data["exp"])
        if exp < int(utcnow().timestamp()):
            return None
        return uid
    except Exception:
        return None


def issue_recovery_codes(session: Session, user_id: int, count: int = 8) -> List[str]:
    """Replace any existing unused/old recovery codes and return new plaintext codes once."""
    existing = session.scalars(select(RecoveryCode).where(RecoveryCode.user_id == user_id)).all()
    for row in existing:
        session.delete(row)
    session.flush()

    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    plaintext_codes: List[str] = []
    for _ in range(count):
        raw = "".join(secrets.choice(alphabet) for _ in range(8))
        formatted = f"{raw[:4]}-{raw[4:]}"
        plaintext_codes.append(formatted)
        session.add(
            RecoveryCode(
                user_id=user_id,
                code_hash=hash_password(normalize_recovery_code(formatted)),
            )
        )
    session.flush()
    return plaintext_codes


def consume_recovery_code(session: Session, user_id: int, candidate_code: str) -> bool:
    """Verify and consume one unused recovery code for the user."""
    norm = normalize_recovery_code(candidate_code)
    if len(norm) < 6:
        return False
    rows = session.scalars(
        select(RecoveryCode)
        .where(RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None))
        .order_by(RecoveryCode.id.asc())
    ).all()
    for row in rows:
        if verify_password(norm, row.code_hash):
            row.used_at = utcnow()
            session.flush()
            return True
    return False


def count_remaining_recovery_codes(session: Session, user_id: int) -> int:
    """Count unused recovery codes remaining for a user."""
    rows = session.scalars(
        select(RecoveryCode).where(
            RecoveryCode.user_id == user_id, RecoveryCode.used_at.is_(None)
        )
    ).all()
    return len(rows)


def create_invite_link(
    session: Session,
    created_by_user_id: Optional[int],
    label: str = "",
    invited_email: str = "",
    max_uses: int = 1,
    expires_hours: Optional[int] = 168,
    role_is_admin: bool = False,
) -> Tuple[InviteLink, str]:
    """Create a new invite link record and return (InviteLink, raw_token)."""
    raw_token = f"argos_inv_{secrets.token_urlsafe(24)}"
    expires_at = utcnow() + timedelta(hours=expires_hours) if expires_hours else None
    clean_email = invited_email.strip().lower()[:255] or None
    resolved_label = label.strip()[:120] or (clean_email or "")[:120]
    invite = InviteLink(
        token_hash=hash_token(raw_token),
        label=resolved_label,
        invited_email=clean_email,
        created_by_user_id=created_by_user_id,
        role_is_admin=role_is_admin,
        max_uses=max(1, max_uses),
        uses_count=0,
        expires_at=expires_at,
    )
    session.add(invite)
    session.flush()
    return invite, raw_token


def find_valid_invite(session: Session, raw_token: str) -> Optional[InviteLink]:
    """Return active non-expired unexhausted InviteLink or None."""
    if not raw_token:
        return None
    invite = session.scalar(
        select(InviteLink).where(InviteLink.token_hash == hash_token(raw_token))
    )
    if not invite:
        return None
    now = utcnow()
    if invite.revoked_at is not None:
        return None
    if invite.expires_at is not None and invite.expires_at < now:
        return None
    if invite.uses_count >= invite.max_uses:
        return None
    return invite


def create_password_reset_token(
    session: Session,
    user_id: int,
    created_by_user_id: Optional[int],
    expires_minutes: int = 15,
) -> Tuple[PasswordResetToken, str]:
    """Create a single-use short-lived admin reset token for email-free password recovery."""
    raw_token = f"argos_rst_{secrets.token_urlsafe(24)}"
    row = PasswordResetToken(
        user_id=user_id,
        token_hash=hash_token(raw_token),
        created_by_user_id=created_by_user_id,
        expires_at=utcnow() + timedelta(minutes=max(1, expires_minutes)),
    )
    session.add(row)
    session.flush()
    return row, raw_token


def find_valid_reset_token(session: Session, raw_token: str) -> Optional[PasswordResetToken]:
    """Return active single-use PasswordResetToken or None."""
    if not raw_token:
        return None
    row = session.scalar(
        select(PasswordResetToken).where(PasswordResetToken.token_hash == hash_token(raw_token))
    )
    if not row or row.used_at is not None or row.expires_at < utcnow():
        return None
    return row


def get_owner_circle_viewer_ids(session: Session, owner_user_id: int) -> Set[int]:
    """Return viewer user IDs granted access to owner's wishlist circle."""
    rows = session.scalars(
        select(WishlistShare.viewer_user_id).where(WishlistShare.owner_user_id == owner_user_id)
    ).all()
    return set(rows)


def set_owner_circle_viewer_ids(
    session: Session, owner_user_id: int, viewer_ids: Iterable[int]
) -> List[int]:
    """Replace owner's default wishlist circle viewers."""
    clean_ids = sorted({int(v) for v in viewer_ids if int(v) != owner_user_id})
    existing = session.scalars(
        select(WishlistShare).where(WishlistShare.owner_user_id == owner_user_id)
    ).all()
    for row in existing:
        session.delete(row)
    session.flush()
    for vid in clean_ids:
        session.add(WishlistShare(owner_user_id=owner_user_id, viewer_user_id=vid))
    session.flush()
    return clean_ids


def set_item_share_viewer_ids(
    session: Session, watch_item_id: int, owner_user_id: Optional[int], viewer_ids: Iterable[int]
) -> List[int]:
    """Replace explicit per-item wishlist viewer grants."""
    clean_ids = sorted({int(v) for v in viewer_ids if owner_user_id is None or int(v) != owner_user_id})
    existing = session.scalars(
        select(WatchItemShare).where(WatchItemShare.watch_item_id == watch_item_id)
    ).all()
    for row in existing:
        session.delete(row)
    session.flush()
    for vid in clean_ids:
        session.add(WatchItemShare(watch_item_id=watch_item_id, viewer_user_id=vid))
    session.flush()
    return clean_ids


def can_viewer_see_wishlist_item(
    session: Session,
    item: WatchItem,
    viewer_user_id: Optional[int],
    owner_circle_ids: Optional[Set[int]] = None,
    item_share_ids: Optional[Set[int]] = None,
) -> bool:
    """Return True if viewer is permitted to see this wishlisted item."""
    if not item.is_wishlisted or item.status == "archived":
        return False
    if viewer_user_id is None:
        return False
    if item.user_id == viewer_user_id:
        return True
    vis = (item.wishlist_visibility or "private").strip().lower()
    if vis == "private":
        return False
    if vis == "all_users":
        return True
    if vis == "circle":
        circle = (
            owner_circle_ids
            if owner_circle_ids is not None
            else (get_owner_circle_viewer_ids(session, item.user_id) if item.user_id else set())
        )
        return viewer_user_id in circle
    if vis == "selected_users":
        explicit = (
            item_share_ids
            if item_share_ids is not None
            else set(
                session.scalars(
                    select(WatchItemShare.viewer_user_id).where(
                        WatchItemShare.watch_item_id == item.id
                    )
                ).all()
            )
        )
        if explicit:
            return viewer_user_id in explicit
        circle = (
            owner_circle_ids
            if owner_circle_ids is not None
            else (get_owner_circle_viewer_ids(session, item.user_id) if item.user_id else set())
        )
        return viewer_user_id in circle
    return False


def serialize_anonymous_claim_for_viewer(
    item: WatchItem, claim: Optional[WishlistClaim], viewer_user_id: Optional[int]
) -> Optional[dict]:
    """Strictly omit claim state for the watch owner; expose anonymous status to buyers only."""
    if viewer_user_id is None or item.user_id == viewer_user_id:
        return None
    is_claimed = claim is not None
    return {
        "is_claimed": is_claimed,
        "claim_status": "Already claimed" if is_claimed else "Available",
        "claimed_by_me": bool(claim is not None and claim.claimed_by_user_id == viewer_user_id),
        "claimed_at": claim.claimed_at.isoformat() if (claim and claim.claimed_at) else None,
    }


_CF_JWKS_CLIENTS: dict[str, object] = {}


def _get_cf_jwks_client(certs_url: str):
    import jwt

    client = _CF_JWKS_CLIENTS.get(certs_url)
    if client is None:
        client = jwt.PyJWKClient(certs_url, cache_jwk_set=True, lifespan=3600)
        _CF_JWKS_CLIENTS[certs_url] = client
    return client


def verify_cf_access_jwt(
    token: str, settings: Settings, jwks_client: Optional[object] = None
) -> Optional[str]:
    """Verify Cloudflare Access RS256 JWT and return normalized lowercase email, or None."""
    raw = (token or "").strip()
    team = (settings.cf_access_team_domain or "").strip().removeprefix("https://").removeprefix("http://").rstrip("/")
    aud = (settings.cf_access_aud or "").strip()
    if not raw or not team or not aud:
        return None
    try:
        import jwt

        issuer = f"https://{team}"
        certs_url = f"{issuer}/cdn-cgi/access/certs"
        client = jwks_client if jwks_client is not None else _get_cf_jwks_client(certs_url)
        signing_key = client.get_signing_key_from_jwt(raw)
        payload = jwt.decode(
            raw,
            signing_key.key,
            algorithms=["RS256"],
            audience=aud,
            issuer=issuer,
        )
        email = str(payload.get("email") or "").strip().lower()
        return email or None
    except Exception:
        return None


def _unique_username_from_email(session: Session, email: str) -> str:
    local = email.split("@", 1)[0].lower()
    base = "".join(ch if (ch.isalnum() or ch in ("_", "-")) else "_" for ch in local).strip("_")[:48] or "member"
    if len(base) < 2:
        base = f"{base}_user"
    candidate = base
    suffix = 2
    while session.scalar(select(User).where(User.username == candidate)) is not None:
        candidate = f"{base[:42]}_{suffix}"
        suffix += 1
    return candidate


def resolve_or_provision_cf_user(
    session: Session, verified_email: str, settings: Settings
) -> Optional[User]:
    """Resolve an Argos User matching verified Cloudflare Access email, or auto-provision."""
    clean_email = verified_email.strip().lower()
    if not clean_email:
        return None

    user = session.scalar(select(User).where(func.lower(User.email) == clean_email))
    if user:
        return user

    admin_emails = {
        e.strip().lower()
        for e in (settings.cf_access_admin_emails or "").split(",")
        if e.strip()
    }
    if clean_email in admin_emails:
        admin = session.scalars(
            select(User).where(User.is_admin.is_(True)).order_by(User.id.asc())
        ).first()
        if admin:
            if not admin.email:
                admin.email = clean_email
                session.flush()
            return admin

    if not settings.cf_access_auto_provision:
        return None

    uname = _unique_username_from_email(session, clean_email)
    disp = " ".join(w.capitalize() for w in uname.replace("_", " ").replace("-", " ").split()) or uname
    new_user = User(
        username=uname,
        email=clean_email,
        display_name=disp[:120],
        password_hash="",
        api_token=f"argos_{secrets.token_urlsafe(24)}",
        is_admin=clean_email in admin_emails,
        home_postal="",
        home_city="",
        craigslist_site="",
        facebook_city_slug="",
        locale_configured=False,
    )
    session.add(new_user)
    session.flush()
    return new_user


def _cf_policy_endpoints(settings: Settings) -> Optional[Tuple[str, str, str]]:
    tok = (settings.cf_access_api_token or "").strip()
    acc = (settings.cf_access_account_id or "").strip()
    pol = (settings.cf_access_policy_id or "").strip()
    app = (settings.cf_access_app_id or "").strip()
    if not tok or not acc or not pol:
        return None
    base = f"https://api.cloudflare.com/client/v4/accounts/{acc}/access"
    reusable_url = f"{base}/policies/{pol}"
    app_url = f"{base}/apps/{app}/policies/{pol}" if app else reusable_url
    return tok, reusable_url, app_url


def protected_admin_emails(settings: Settings) -> Set[str]:
    """Return normalized emails configured as protected Cloudflare admins."""
    return {
        e.strip().lower()
        for e in (settings.cf_access_admin_emails or "").split(",")
        if e.strip()
    }


def invite_status_label(invite: InviteLink, now=None) -> str:
    """Return concise invite lifecycle status."""
    cur = now or utcnow()
    if invite.revoked_at is not None:
        return "revoked"
    if invite.uses_count >= invite.max_uses:
        return "used"
    if invite.expires_at is not None and invite.expires_at < cur:
        return "expired"
    return "active"


def prune_inactive_invites(session: Session, older_than_days: int = 14) -> int:
    """Delete inactive (revoked/used/expired) invite rows older than the retention window."""
    now = utcnow()
    rows = session.scalars(select(InviteLink)).all()
    removed = 0
    if older_than_days <= 0:
        for inv in rows:
            if invite_status_label(inv, now) != "active":
                session.delete(inv)
                removed += 1
        session.flush()
        return removed

    cutoff = now - timedelta(days=older_than_days)
    for inv in rows:
        st = invite_status_label(inv, now)
        if st == "revoked" and inv.revoked_at is not None and inv.revoked_at < cutoff:
            if inv.expires_at is None or inv.expires_at < now:
                session.delete(inv)
                removed += 1
        elif st == "expired" and inv.expires_at is not None and inv.expires_at < cutoff:
            session.delete(inv)
            removed += 1
        elif st == "used" and inv.created_at < cutoff:
            session.delete(inv)
            removed += 1
    session.flush()
    return removed


async def _fetch_cf_policy(client, settings: Settings) -> Optional[Tuple[dict, str, dict]]:
    cfg_ep = _cf_policy_endpoints(settings)
    if not cfg_ep:
        return None
    tok, reusable_url, app_url = cfg_ep
    headers = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
    get_url = app_url
    resp = await client.get(get_url, headers=headers)
    if resp.status_code == 404 and app_url != reusable_url:
        get_url = reusable_url
        resp = await client.get(get_url, headers=headers)
    resp.raise_for_status()
    policy = resp.json().get("result") or {}
    put_url = reusable_url if policy.get("reusable") else get_url
    return policy, put_url, headers


async def _put_cf_policy(client, policy: dict, include: list, put_url: str, headers: dict) -> None:
    payload = {
        "name": policy.get("name") or "Allow Argos Users",
        "decision": policy.get("decision") or "allow",
        "include": include,
        "exclude": policy.get("exclude") or [],
        "require": policy.get("require") or [],
    }
    if policy.get("session_duration"):
        payload["session_duration"] = policy["session_duration"]
    if policy.get("precedence") is not None and not policy.get("reusable"):
        payload["precedence"] = policy["precedence"]
    put_resp = await client.put(put_url, headers=headers, json=payload)
    put_resp.raise_for_status()


async def list_cf_access_allow_emails(settings: Settings) -> dict:
    """Fetch emails currently listed in the configured Cloudflare Access policy."""
    import httpx

    async with httpx.AsyncClient(timeout=10.0) as client:
        fetched = await _fetch_cf_policy(client, settings)
    if not fetched:
        return {"configured": False, "emails": []}
    policy, _put_url, _headers = fetched
    emails: List[str] = []
    for rule in policy.get("include") or []:
        if isinstance(rule, dict) and isinstance(rule.get("email"), dict):
            em = str(rule["email"].get("email") or "").strip()
            if em:
                emails.append(em)
    return {
        "configured": True,
        "policy_name": policy.get("name", ""),
        "emails": emails,
    }


async def sync_cf_access_allow_email(email: str, settings: Settings) -> dict:
    """Idempotently add an email address to the Cloudflare Access Allow policy."""
    import httpx

    clean_email = (email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        return {"synced": False, "reason": "invalid_email"}

    async with httpx.AsyncClient(timeout=12.0) as client:
        fetched = await _fetch_cf_policy(client, settings)
        if not fetched:
            return {"synced": False, "reason": "not_configured"}
        policy, put_url, headers = fetched

        include = list(policy.get("include") or [])
        existing = {
            str(r["email"].get("email") or "").strip().lower()
            for r in include
            if isinstance(r, dict) and isinstance(r.get("email"), dict)
        }
        if clean_email in existing:
            return {
                "synced": True,
                "already_present": True,
                "email": clean_email,
                "total_emails": len(existing),
            }

        include.append({"email": {"email": clean_email}})
        await _put_cf_policy(client, policy, include, put_url, headers)
        return {
            "synced": True,
            "already_present": False,
            "email": clean_email,
            "total_emails": len(existing) + 1,
        }


async def remove_cf_access_allow_email(email: str, settings: Settings) -> dict:
    """Idempotently remove an email address from the Cloudflare Access Allow policy."""
    import httpx

    clean_email = (email or "").strip().lower()
    if not clean_email or "@" not in clean_email:
        return {"removed": False, "reason": "invalid_email"}

    async with httpx.AsyncClient(timeout=12.0) as client:
        fetched = await _fetch_cf_policy(client, settings)
        if not fetched:
            return {"removed": False, "reason": "not_configured"}
        policy, put_url, headers = fetched

        include = list(policy.get("include") or [])
        filtered = []
        matched = False
        for rule in include:
            if isinstance(rule, dict) and isinstance(rule.get("email"), dict):
                em = str(rule["email"].get("email") or "").strip().lower()
                if em == clean_email:
                    matched = True
                    continue
            filtered.append(rule)

        if not matched:
            return {"removed": True, "already_absent": True, "email": clean_email}

        await _put_cf_policy(client, policy, filtered, put_url, headers)
        return {"removed": True, "already_absent": False, "email": clean_email}


def sign_worker_invite_token(invite: InviteLink, settings: Settings) -> Optional[str]:
    """Mint an HMAC-SHA256 signed URL for the Cloudflare Worker edge invite gate."""
    worker_url = (settings.cf_invite_worker_url or "").strip().rstrip("/")
    secret = (settings.cf_invite_hmac_secret or "").strip()
    if not worker_url or not secret:
        return None
    exp_ts = 0
    if invite.expires_at is not None:
        dt = invite.expires_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        exp_ts = int(dt.timestamp())
    claims = {
        "j": invite.token_hash[:16],
        "m": max(1, int(invite.max_uses or 1)),
        "e": exp_ts,
        "l": (invite.label or "")[:60],
    }
    payload_bytes = json.dumps(claims, separators=(",", ":")).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), payload_b64.encode("ascii"), hashlib.sha256).digest()
    sig_b64 = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{worker_url}/?t={payload_b64}.{sig_b64}"


async def revoke_worker_invite(jti: str, settings: Settings) -> bool:
    """Propagate an invite revocation to the Cloudflare Worker KV store."""
    import httpx

    worker_url = (settings.cf_invite_worker_url or "").strip().rstrip("/")
    secret = (settings.cf_invite_hmac_secret or "").strip()
    if not worker_url or not secret or not jti:
        return False
    async with httpx.AsyncClient(timeout=8.0) as client:
        resp = await client.post(
            f"{worker_url}/api/revoke",
            headers={"Authorization": f"Bearer {secret}"},
            json={"jti": jti},
        )
        resp.raise_for_status()
        return True

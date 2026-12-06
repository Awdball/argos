"""Geographic distance and dynamic value-based radius helpers."""

import math
from typing import Optional

from argos.config import Settings


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Compute great-circle distance between two coordinates in statute miles."""
    earth_radius_miles = 3958.7613
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    )
    c = 2.0 * math.atan2(math.sqrt(a), math.sqrt(1.0 - a))
    return round(earth_radius_miles * c, 2)


def recommended_radius_miles(estimated_value_usd: Optional[float], settings: Settings) -> int:
    """Scale search radius dynamically from the 15-mile + 5-mile baseline."""
    if estimated_value_usd is None or estimated_value_usd < 200.0:
        return settings.radius_base_miles
    if estimated_value_usd < 500.0:
        return settings.radius_mid_miles
    return settings.radius_high_miles

def settings_for_user(base: Settings, user: Optional[object]) -> Settings:
    """Return a Settings copy overridden with a User's locale and Telegram target."""
    if user is None:
        return base
    updates: dict = {}
    if getattr(user, "home_postal", None):
        updates["home_postal"] = user.home_postal
    if getattr(user, "home_lat", None) is not None and getattr(user, "home_lon", None) is not None:
        updates["home_lat"] = float(user.home_lat)
        updates["home_lon"] = float(user.home_lon)
    if getattr(user, "craigslist_site", None):
        updates["craigslist_site"] = user.craigslist_site
    if getattr(user, "facebook_city_slug", None):
        updates["facebook_city_slug"] = user.facebook_city_slug
    if getattr(user, "telegram_chat_id", None):
        updates["telegram_chat_id"] = int(user.telegram_chat_id)
    return base.model_copy(update=updates) if updates else base


async def geocode_postal(postal: str) -> Optional[tuple[float, float]]:
    """Resolve US ZIP code coordinates via Zippopotam.us without an API key."""
    import httpx

    clean = (postal or "").strip().split("-")[0]
    if not clean.isdigit() or len(clean) != 5:
        return None
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(f"https://api.zippopotam.us/us/{clean}")
            if resp.status_code != 200:
                return None
            places = resp.json().get("places") or []
            if not places:
                return None
            return float(places[0]["latitude"]), float(places[0]["longitude"])
    except Exception:
        return None


def suggest_market_slug(city: str) -> str:
    """Convert a town/city name into a lowercase marketplace city slug fallback."""
    cleaned = "".join(ch.lower() for ch in (city or "") if ch.isalpha())
    return cleaned


async def lookup_postal_place(postal: str) -> Optional[dict]:
    """Resolve US ZIP code city, state, coordinates, and suggested market slug."""
    import httpx

    clean = (postal or "").strip().split("-")[0]
    if not clean.isdigit() or len(clean) != 5:
        return None
    try:
        async with httpx.AsyncClient(timeout=6.0) as client:
            resp = await client.get(f"https://api.zippopotam.us/us/{clean}")
            if resp.status_code != 200:
                return None
            places = resp.json().get("places") or []
            if not places:
                return None
            p = places[0]
            city = str(p.get("place name") or "").strip()
            state_abbr = str(p.get("state abbreviation") or "").strip()
            return {
                "postal": clean,
                "city": city,
                "state_abbr": state_abbr,
                "label": f"{city}, {state_abbr}".strip(", "),
                "lat": float(p["latitude"]),
                "lon": float(p["longitude"]),
                "suggested_slug": suggest_market_slug(city),
            }
    except Exception:
        return None

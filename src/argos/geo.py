"""Geographic distance, US marketplace metro resolution, and dynamic radius helpers."""

import math
import re
from typing import Dict, Optional, Tuple

from argos.config import Settings

# Major US Craigslist / Facebook Marketplace metro hubs (slug, lat, lon)
_US_MARKET_METROS: Tuple[Tuple[str, float, float], ...] = (
    ("atlanta", 33.7490, -84.3880),
    ("austin", 30.2672, -97.7431),
    ("baltimore", 39.2904, -76.6122),
    ("birmingham", 33.5186, -86.8104),
    ("boise", 43.6150, -116.2023),
    ("boston", 42.3601, -71.0589),
    ("buffalo", 42.8864, -78.8784),
    ("charlotte", 35.2271, -80.8431),
    ("chicago", 41.8781, -87.6298),
    ("cincinnati", 39.1031, -84.5120),
    ("cleveland", 41.4993, -81.6944),
    ("columbus", 39.9612, -82.9988),
    ("dallas", 32.7767, -96.7970),
    ("denver", 39.7392, -104.9903),
    ("detroit", 42.3314, -83.0458),
    ("elpaso", 31.7619, -106.4850),
    ("fortmyers", 26.6406, -81.8723),
    ("fresno", 36.7378, -119.7871),
    ("gainesville", 29.6516, -82.3248),
    ("grandrapids", 42.9634, -85.6681),
    ("hartford", 41.7658, -72.6734),
    ("honolulu", 21.3069, -157.8583),
    ("houston", 29.7604, -95.3698),
    ("indianapolis", 39.7684, -86.1581),
    ("jacksonville", 30.3322, -81.6557),
    ("kansascity", 39.0997, -94.5786),
    ("knoxville", 35.9606, -83.9207),
    ("lasvegas", 36.1699, -115.1398),
    ("losangeles", 34.0522, -118.2437),
    ("louisville", 38.2527, -85.7585),
    ("madison", 43.0731, -89.4012),
    ("memphis", 35.1495, -90.0490),
    ("miami", 25.7617, -80.1918),
    ("milwaukee", 43.0389, -87.9065),
    ("minneapolis", 44.9778, -93.2650),
    ("nashville", 36.1627, -86.7816),
    ("neworleans", 29.9511, -90.0715),
    ("newyork", 40.7128, -74.0060),
    ("norfolk", 36.8508, -76.2859),
    ("oklahomacity", 35.4676, -97.5164),
    ("omaha", 41.2565, -95.9345),
    ("orlando", 28.5383, -81.3792),
    ("philadelphia", 39.9526, -75.1652),
    ("phoenix", 33.4484, -112.0740),
    ("pittsburgh", 40.4406, -79.9959),
    ("portland", 45.5152, -122.6784),
    ("providence", 41.8240, -71.4128),
    ("raleigh", 35.7796, -78.6382),
    ("richmond", 37.5407, -77.4360),
    ("sacramento", 38.5816, -121.4944),
    ("saltlakecity", 40.7608, -111.8910),
    ("sanantonio", 29.4241, -98.4936),
    ("sandiego", 32.7157, -117.1611),
    ("sfbay", 37.7749, -122.4194),
    ("seattle", 47.6062, -122.3321),
    ("spacecoast", 28.3922, -80.6077),
    ("spokane", 47.6588, -117.4260),
    ("stlouis", 38.6270, -90.1994),
    ("syracuse", 43.0481, -76.1474),
    ("tampa", 27.9506, -82.4572),
    ("tucson", 32.2226, -110.9747),
    ("tulsa", 36.1540, -95.9928),
    ("washingtondc", 38.9072, -77.0369),
    ("wichita", 37.6872, -97.3301),
)

_CITY_STATE_RE = re.compile(r"^([A-Za-z .'-]{2,48}),\s*([A-Za-z]{2})(?:\b|$)")
_LOCATION_COORD_CACHE: Dict[str, Optional[Tuple[float, float]]] = {}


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


def suggest_market_slug(
    city: str,
    lat: Optional[float] = None,
    lon: Optional[float] = None,
) -> str:
    """Resolve the nearest US Craigslist / Facebook Marketplace metro slug for a location."""
    if lat is not None and lon is not None:
        best_slug = ""
        best_dist = 999999.0
        for slug, m_lat, m_lon in _US_MARKET_METROS:
            d = haversine_miles(lat, lon, m_lat, m_lon)
            if d < best_dist:
                best_dist = d
                best_slug = slug
        if best_slug and best_dist <= 200.0:
            return best_slug
    return "".join(ch.lower() for ch in (city or "") if ch.isalpha())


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


async def lookup_postal_place(postal: str) -> Optional[dict]:
    """Resolve US ZIP code city, state, coordinates, and suggested metro market slug."""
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
            lat = float(p["latitude"])
            lon = float(p["longitude"])
            return {
                "postal": clean,
                "city": city,
                "state_abbr": state_abbr,
                "label": f"{city}, {state_abbr}".strip(", "),
                "lat": lat,
                "lon": lon,
                "suggested_slug": suggest_market_slug(city, lat=lat, lon=lon),
            }
    except Exception:
        return None


_US_STATE_CENTROIDS: Dict[str, Tuple[float, float]] = {
    "al": (32.78, -86.83), "ak": (64.20, -149.49), "az": (34.27, -111.66),
    "ar": (34.97, -92.37), "ca": (36.78, -119.42), "co": (39.06, -105.31),
    "ct": (41.60, -72.70), "de": (38.91, -75.53), "fl": (28.63, -82.45),
    "ga": (32.64, -83.43), "hi": (19.90, -155.58), "id": (44.07, -114.74),
    "il": (40.00, -89.20), "in": (39.85, -86.26), "ia": (42.01, -93.21),
    "ks": (38.53, -96.73), "ky": (37.67, -84.67), "la": (31.17, -91.87),
    "me": (45.25, -69.45), "md": (39.05, -76.64), "ma": (42.41, -71.38),
    "mi": (44.31, -85.60), "mn": (46.73, -94.69), "ms": (32.74, -89.68),
    "mo": (38.46, -92.29), "mt": (46.88, -110.36), "ne": (41.49, -99.90),
    "nv": (38.80, -116.42), "nh": (43.19, -71.57), "nj": (40.06, -74.41),
    "nm": (34.52, -105.87), "ny": (42.95, -75.53), "nc": (35.76, -79.02),
    "nd": (47.55, -101.00), "oh": (40.42, -82.91), "ok": (35.47, -97.52),
    "or": (43.80, -120.55), "pa": (41.20, -77.19), "ri": (41.58, -71.48),
    "sc": (33.84, -81.16), "sd": (43.97, -99.90), "tn": (35.52, -86.58),
    "tx": (31.47, -99.33), "ut": (39.32, -111.09), "vt": (44.56, -72.58),
    "va": (37.43, -78.66), "wa": (47.75, -120.74), "wv": (38.60, -80.45),
    "wi": (43.78, -88.79), "wy": (43.08, -107.29), "dc": (38.91, -77.04),
}


async def resolve_city_state_coords(location_text: str) -> Optional[Tuple[float, float]]:
    """Resolve a 'City, ST' string to (lat, lon) via Zippopotam -> Nominatim -> state center."""
    import httpx
    from urllib.parse import quote

    m = _CITY_STATE_RE.match((location_text or "").strip())
    if not m:
        return None
    city = " ".join(m.group(1).strip().split())
    state = m.group(2).strip().lower()
    cache_key = f"{city.lower()},{state}"
    if cache_key in _LOCATION_COORD_CACHE:
        return _LOCATION_COORD_CACHE[cache_key]

    coords: Optional[Tuple[float, float]] = None
    try:
        async with httpx.AsyncClient(
            timeout=5.0,
            headers={"User-Agent": "ArgosDealWatch/2.0"},
        ) as client:
            resp = await client.get(
                f"https://api.zippopotam.us/us/{state}/{quote(city.lower())}"
            )
            if resp.status_code == 200:
                places = resp.json().get("places") or []
                if places:
                    coords = (float(places[0]["latitude"]), float(places[0]["longitude"]))
            if coords is None:
                nom = await client.get(
                    "https://nominatim.openstreetmap.org/search",
                    params={"q": f"{city}, {state.upper()}, USA", "format": "json", "limit": 1},
                )
                if nom.status_code == 200:
                    hits = nom.json() or []
                    if hits and hits[0].get("lat") and hits[0].get("lon"):
                        coords = (float(hits[0]["lat"]), float(hits[0]["lon"]))
    except Exception:
        coords = None

    if coords is None and state in _US_STATE_CENTROIDS:
        coords = _US_STATE_CENTROIDS[state]

    if len(_LOCATION_COORD_CACHE) >= 512:
        _LOCATION_COORD_CACHE.clear()
    _LOCATION_COORD_CACHE[cache_key] = coords
    return coords

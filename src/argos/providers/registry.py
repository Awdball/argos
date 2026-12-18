"""Provider plugin registry."""

from typing import Dict, List, Optional, Type

from argos.config import Settings
from argos.providers.base import BaseProvider

_REGISTRY: Dict[str, BaseProvider] = {}
_LOADED = False


def register_provider(cls: Type[BaseProvider]) -> Type[BaseProvider]:
    """Class decorator registering a provider instance by capabilities.name."""
    instance = cls()
    _REGISTRY[instance.capabilities.name] = instance
    return cls


def load_all_providers() -> None:
    """Import all built-in provider modules once so decorators execute."""
    global _LOADED
    if _LOADED:
        return
    from argos.providers import (  # noqa: F401
        autozone,
        bestbuy_browser,
        costco_browser,
        craigslist,
        ebay,
        facebook_browser,
        holley_refurb,
        homedepot,
        reddit_classifieds,
        salterracing,
        slickdeals,
        stock_page,
        target_browser,
        universal_retail,
        walmart_browser,
        woot,
    )

    _LOADED = True


def get_provider(name: str) -> Optional[BaseProvider]:
    """Return a registered provider by slug name."""
    load_all_providers()
    return _REGISTRY.get(name)


def all_providers() -> Dict[str, BaseProvider]:
    """Return all registered provider instances."""
    load_all_providers()
    return dict(_REGISTRY)


def default_active_providers() -> List[str]:
    """Return all registered provider names for new watch items."""
    load_all_providers()
    return list(_REGISTRY.keys())


_VERTICAL_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "firearms",
        (
            "firearm",
            "rifle",
            "pistol",
            "handgun",
            "shotgun",
            "gun",
            "22lr",
            ".22lr",
            "9mm",
            "5.56",
            "ar-15",
            "ar15",
            "ammunition",
            "ammo",
            "suppressor",
            "upper receiver",
            "gbmfg",
            "grey birch",
        ),
    ),
    (
        "automotive",
        (
            "automotive",
            "auto_parts",
            "performance_auto",
            "car_parts",
            "mustang",
            "ford",
            "chevy",
            "holley",
            "carburetor",
            "efi",
            "distributor",
            "radiator",
            "clutch",
            "transmission",
            "throwout",
            "damper",
            "fuel pressure",
            "dipstick",
        ),
    ),
    (
        "pc_gaming",
        (
            "steam",
            "steam key",
            "dlc",
            "pc key",
            "cd key",
            "epic games",
            "gog",
            "pc game",
            "expansion pc",
            "loaded.com",
        ),
    ),
    (
        "electronics",
        (
            "electronic",
            "computer",
            "laptop",
            "mac mini",
            "macbook",
            "gpu",
            "ddr4",
            "ddr5",
            "ram kit",
            "ssd",
            "oled",
            "bravia",
            "monitor",
            "gaming",
            "console",
            "ups",
            "sinewave",
            "scanner",
            "metrox",
        ),
    ),
    (
        "tools",
        (
            "tool",
            "milwaukee",
            "dewalt",
            "makita",
            "blower",
            "trimmer",
            "compressor",
            "drill",
            "saw",
            "welder",
            "home_improvement",
            "hardware",
            "appliance",
            "instant pot",
        ),
    ),
    ("lego", ("lego",)),
    ("toys", ("toy", "needoh", "plush", "squishy", "collectible")),
    ("apparel", ("apparel", "jacket", "arc'teryx", "arcteryx", "skate", "hoody", "shoe")),
)


def classify_item_vertical(category: str = "", item_text: str = "") -> str:
    """Map an arbitrary AI category or product text into a canonical vertical slug."""
    blob = f"{category} {item_text}".lower()
    for vertical, tokens in _VERTICAL_RULES:
        if any(tok in blob for tok in tokens):
            return vertical
    return "general"


def select_providers_for_item(
    category: str = "",
    item_text: str = "",
    *,
    has_watch_url: bool = False,
) -> List[str]:
    """Choose only providers relevant to an item's business vertical and policy rules."""
    load_all_providers()
    vertical = classify_item_vertical(category, item_text)
    selected: List[str] = []
    for name, prov in _REGISTRY.items():
        if name == "stock_page":
            if has_watch_url:
                selected.append(name)
            continue
        if vertical == "pc_gaming" and name in ("craigslist", "facebook_browser", "costco_browser"):
            continue
        cap = prov.capabilities
        if vertical in cap.excluded_categories:
            continue
        if "*" in cap.categories or vertical in cap.categories:
            selected.append(name)
    if "universal_retail" in _REGISTRY and "universal_retail" not in selected:
        selected.append("universal_retail")
    return selected


def list_providers(settings: Settings) -> List[dict]:
    """Return serializable metadata and configuration status for all providers."""
    load_all_providers()
    result = []
    for name, prov in _REGISTRY.items():
        cap = prov.capabilities
        result.append(
            {
                "name": name,
                "display_name": cap.display_name,
                "market_type": cap.market_type,
                "configured": prov.is_configured(settings),
                "supports_geo": cap.supports_geo,
                "supports_shipping": cap.supports_shipping,
                "requires_api_key": cap.requires_api_key,
                "estimated_cost_per_call_usd": cap.estimated_cost_per_call_usd,
                "normal_interval_minutes": cap.normal_interval_minutes,
                "hot_interval_minutes": cap.hot_interval_minutes,
            }
        )
    return result

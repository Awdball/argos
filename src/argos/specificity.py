"""Deterministic, zero-LLM specificity validation for watch item intake.

Argos is designed for tracking specific products users already know they want
(brand + model/SKU or a direct product URL), not open-ended shopping discovery
like "cheap tv" or "good jacket".
"""

import re
from typing import Tuple

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_PRICE_PHRASE_RE = re.compile(
    r"\b(?:under|below|less\s+than|max|up\s+to|around|about)\s*\$?\s*\d+(?:[.,]\d+)?\b|\$\s*\d+(?:[.,]\d+)?\b",
    re.IGNORECASE,
)
_TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9.+\-/']*", re.IGNORECASE)

_STOP_WORDS = frozenset({
    "a", "an", "the", "for", "of", "with", "and", "or", "in", "on", "to", "my",
    "some", "any", "sale", "deal", "deals", "buy", "want", "looking", "find",
    "me", "item", "product", "stuff", "thing", "things", "something",
})

_VAGUE_MODIFIERS = frozenset({
    "cheap", "cheapest", "budget", "affordable", "inexpensive", "low", "cost",
    "good", "best", "nice", "great", "decent", "quality", "reliable", "top",
    "used", "new", "refurbished", "refurb", "open", "box", "discounted",
    "discount", "clearance", "small", "medium", "large", "xl", "xxl", "big",
    "mini", "compact", "portable", "wireless", "bluetooth", "smart", "gaming",
    "outdoor", "camping", "hiking", "winter", "summer", "mens", "womens",
    "men", "women", "men's", "women's", "unisex", "black", "white", "blue",
    "red", "green", "gray", "grey", "brown", "tan", "navy", "silver", "gold",
    "heavy", "lightweight", "waterproof", "rugged", "durable", "fast",
})

_GENERIC_SPEC_TOKENS = frozenset({
    "4k", "8k", "1080p", "1440p", "720p", "hd", "uhd", "fhd", "qhd",
    "led", "lcd", "oled", "qled", "miniled", "hdr", "wifi", "wi-fi",
    "usb", "usb-c", "hdmi", "inch", "inches", "in", "ft", "lb", "lbs",
})

_GENERIC_CATEGORIES = frozenset({
    "tv", "tvs", "television", "televisions", "laptop", "laptops", "computer",
    "computers", "pc", "pcs", "monitor", "monitors", "display", "displays",
    "jacket", "jackets", "coat", "coats", "hoody", "hoodie", "hoodies",
    "shirt", "shirts", "pants", "jeans", "shorts", "shoes", "boots",
    "sneakers", "clothing", "apparel", "gear", "headphones", "earbuds",
    "headset", "speaker", "speakers", "soundbar", "desk", "desks", "chair",
    "chairs", "couch", "sofa", "table", "bed", "mattress", "camera", "cameras",
    "lens", "lenses", "bike", "bikes", "bicycle", "ebike", "watch", "watches",
    "smartwatch", "phone", "phones", "smartphone", "tablet", "tablets",
    "gpu", "graphics", "card", "ssd", "hdd", "drive", "drives", "router",
    "printer", "keyboard", "mouse", "grill", "mower", "saw", "drill", "tool",
    "tools", "tent", "backpack", "bag", "luggage", "blender", "espresso",
    "coffee", "maker", "vacuum", "washer", "dryer", "fridge", "refrigerator",
    "microwave", "fryer", "purifier", "heater", "fan", "generator", "kayak",
    "paddleboard", "golf", "clubs", "weights", "dumbbells", "treadmill",
    "guitar", "amp", "piano", "stroller", "car", "truck", "suv", "motorcycle",
    "trailer", "boat",
})

_REJECTION_HINT = (
    "Too broad — Argos tracks specific products, not open-ended shopping categories. "
    "Include a brand and model/SKU (e.g., 'LG C4 65-inch OLED' or 'Arc\'teryx LEAF Atom LT Hoody') "
    "or paste a direct product URL."
)


def _is_model_or_sku_token(tok: str) -> bool:
    """True for alphanumeric model/SKU codes like 'c4', 'rtx4090', 'ps5', 'wh-1000xm5', '550-510'."""
    clean = tok.strip("'\"")
    if len(clean) < 2:
        return False
    has_alpha = any(c.isalpha() for c in clean)
    has_digit = any(c.isdigit() for c in clean)
    if has_alpha and has_digit:
        return True
    # Hyphenated numeric part numbers like 550-510 or 32-4138006
    if has_digit and "-" in clean and len(clean) >= 5:
        return True
    return False


def validate_watch_specificity(
    raw_request: str,
    *,
    watch_url: str = "",
    watch_mode: str = "deal",
) -> Tuple[bool, str]:
    """Validate that a watch request identifies a concrete product rather than a vague category.

    Returns ``(True, "")`` if accepted, or ``(False, reason_message)`` if rejected.
    """
    clean_url = (watch_url or "").strip()
    if clean_url.startswith(("http://", "https://")):
        return True, ""

    text = (raw_request or "").strip()
    if not text:
        return False, _REJECTION_HINT

    if _URL_RE.search(text):
        return True, ""

    if str(watch_mode or "deal").strip().lower() == "in_stock":
        return True, ""

    # Strip price constraints before assessing product specificity
    stripped = _PRICE_PHRASE_RE.sub(" ", text)
    raw_tokens = [m.group(0).lower().strip("'\".,") for m in _TOKEN_RE.finditer(stripped)]
    raw_tokens = [t for t in raw_tokens if t]

    meaningful = [
        t for t in raw_tokens
        if t not in _STOP_WORDS and t not in _VAGUE_MODIFIERS
    ]
    if not meaningful:
        return False, _REJECTION_HINT

    # Separate specific anchors (brands, model names, SKUs) from generic category/spec tokens
    specific = []
    for t in meaningful:
        if t in _GENERIC_CATEGORIES or t in _GENERIC_SPEC_TOKENS:
            continue
        # Pure screen-size / dimension numbers like "55", "65", "75" aren't brand/model anchors alone
        if t.isdigit() and len(t) <= 3:
            continue
        specific.append(t)

    # Reject if no brand/model/SKU tokens exist at all (e.g., "cheap 65 inch 4k oled tv")
    if not specific:
        return False, _REJECTION_HINT

    # Single token total (e.g., "tv", "laptop", "sony") unless it's an explicit SKU/model code (e.g., "ps5", "rtx4090")
    if len(meaningful) < 2:
        if len(specific) == 1 and _is_model_or_sku_token(specific[0]) and len(specific[0]) >= 3:
            return True, ""
        return False, _REJECTION_HINT

    # Single non-SKU word + only generic category/spec words (e.g., "cheap sony tv", "apple laptop", "nike shoes")
    if len(specific) == 1 and not _is_model_or_sku_token(specific[0]):
        has_generic_cat = any(t in _GENERIC_CATEGORIES for t in meaningful)
        if has_generic_cat:
            return False, (
                f"Too broad — '{text}' names a brand/category without a specific model or line. "
                "Add the model or SKU (e.g., 'Sony Bravia XR A95L 65-inch' or 'Arc\'teryx LEAF Atom LT') "
                "or paste a direct product URL."
            )

    return True, ""

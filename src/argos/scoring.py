"""Listing evaluation, bundle matching, deduplication, and re-alert logic."""

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Tuple
from urllib.parse import urlparse

from argos.config import Settings
from argos.models import Listing, WatchItem, utcnow
from argos.ai_settings import ai_feature_scope
from argos.ollama_client import chat_json
from argos.providers.base import RawListing
from argos.providers.link_resolver import domain_of

logger = logging.getLogger(__name__)

_CLASSIFIED_WTB_TERMS = (
    "wtb",
    "want to buy",
    "wanted:",
    "looking for",
    "iso ",
)

_UNIVERSAL_NEGATIVE_TERMS = (
    "box only",
    "empty box",
    "manual only",
    "operator's manual",
    "operators manual",
    "owner's manual",
    "owners manual",
    "service manual",
    "user manual",
    "instruction manual",
    "for parts only",
    "parts only",
    "core only",
    "broken",
    "non-working",
    "not working",
    "exploded",
)

_ACCESSORY_PART_TERMS = (
    "wall mount",
    "mounting bracket",
    "hanger for",
    "mount for",
    "bracket for",
    "inlet vent",
    "switch & board",
    "switch and board",
    "housing set",
    "replacement part",
    "replacement parts",
    "compatible with",
    "nozzle for",
    "attachment for",
    "adapter for",
    "strap for",
    "case only",
    "bag only",
    "empty case",
    "carry case only",
)

_PLACEHOLDER_PRICES = {123, 1234, 12345, 9999, 99999}


@dataclass
class EvaluationResult:
    """Outcome of scoring and filtering a candidate RawListing."""

    passed: bool
    landed_cost_usd: float
    deal_score: float
    reason: str
    matched_bundle: bool = False
    matched_bundle_names: List[str] = field(default_factory=list)
    effective_target_usd: Optional[float] = None
    score_breakdown: dict = field(default_factory=dict)


def _contains_term(haystack: str, term: str) -> bool:
    t = (term or "").strip().lower()
    if not t:
        return False
    if re.match(r"^[a-z0-9].*[a-z0-9]$", t):
        is_model_code = (
            len(t) >= 4
            and " " not in t
            and any(c.isalpha() for c in t)
            and any(c.isdigit() for c in t)
        )
        if is_model_code:
            return bool(re.search(rf"\b{re.escape(t)}[a-z0-9-]*\b", haystack))
        return bool(re.search(rf"\b{re.escape(t)}\b", haystack))
    return t in haystack


def _matches_required_tokens(haystack: str, required_tokens: list) -> bool:
    if not required_tokens:
        return True
    for entry in required_tokens:
        if isinstance(entry, list):
            alts = [str(a).strip().lower() for a in entry if str(a).strip()]
            if alts and not any(_contains_term(haystack, a) for a in alts):
                return False
        else:
            parts = [p.strip().lower() for p in str(entry).split("|") if p.strip()]
            if parts and not any(_contains_term(haystack, p) for p in parts):
                return False
    return True



_GENDER_GROUPS = {
    "mens": (r"\bmen'?s\b", r"\bmale\b", r"\bfor\s+men\b"),
    "womens": (r"\bwomen'?s\b", r"\bfemale\b", r"\bladies\b", r"\bfor\s+women\b"),
}

_SIZE_SYNONYMS = {
    "xs": (r"\bxs\b", r"\bx-?small\b", r"\bextra\s*small\b"),
    "s": (r"\bsmall\b", r"\bsize\s+s\b", r"\bsz\s+s\b", r"\(\s*s\s*\)"),
    "m": (r"\bmedium\b", r"\bsize\s+m\b", r"\bsz\s+m\b", r"\(\s*m\s*\)"),
    "l": (r"\blarge\b", r"\bsize\s+l\b", r"\bsz\s+l\b", r"\(\s*l\s*\)"),
    "xl": (r"\bxl\b", r"\bx-?large\b", r"\bextra\s*large\b"),
    "xxl": (r"\bxxl\b", r"\b2xl\b", r"\b2x-?large\b", r"\bxx-?large\b"),
    "xxxl": (r"\bxxxl\b", r"\b3xl\b", r"\b3x-?large\b"),
}

_SIZE_ALIASES = {
    "x-small": "xs", "extra small": "xs", "xs": "xs",
    "small": "s", "sm": "s", "s": "s",
    "medium": "m", "med": "m", "m": "m",
    "large": "l", "lg": "l", "l": "l",
    "x-large": "xl", "extra large": "xl", "xl": "xl",
    "xx-large": "xxl", "2xl": "xxl", "xxl": "xxl",
    "xxx-large": "xxxl", "3xl": "xxxl", "xxxl": "xxxl",
}

_KNOWN_COLORS = (
    "black", "white", "gray", "grey", "charcoal", "silver", "blue", "navy",
    "red", "crimson", "burgundy", "maroon", "green", "olive", "ranger green",
    "crocodile", "coyote", "tan", "khaki", "wolf", "brown", "orange", "yellow",
    "purple", "pink", "teal", "turquoise", "beige", "camo", "multicam",
)


def _normalize_gender(val: str) -> str:
    g = (val or "").strip().lower().replace("'", "")
    if g in ("men", "mens", "male", "m"):
        return "mens"
    if g in ("women", "womens", "female", "ladies", "w", "f"):
        return "womens"
    if g in ("unisex", "any"):
        return "unisex"
    return ""


def _normalize_size(val: str) -> str:
    s = (val or "").strip().lower()
    return _SIZE_ALIASES.get(s, s)


def matches_variant_specs(haystack: str, variant_specs: Optional[dict]) -> Tuple[bool, str]:
    """Deterministically check a listing/benchmark haystack against WatchItem.variant_specs.

    Enforces must_exclude, must_include (supports '|' OR alternatives), gender,
    clothing size, and color preferences without any LLM calls.
    """
    if not isinstance(variant_specs, dict) or not variant_specs:
        return True, ""
    hay = (haystack or "").lower()

    # 1. Excluded variant/edition tokens (e.g., "Commercial", "SV", "SL")
    for ex in variant_specs.get("must_exclude") or []:
        term = str(ex or "").strip()
        if term and _contains_term(hay, term):
            return False, f"variant_excluded:{term}"

    # 2. Required variant/edition tokens (e.g., ["LEAF|PRO"] or ["LEAF", "Gen 2"])
    must_inc = [x for x in (variant_specs.get("must_include") or []) if str(x or "").strip()]
    if must_inc and not _matches_required_tokens(hay, must_inc):
        return False, "variant_missing_required"

    # 3. Gender constraint: hard-reject opposite gender if explicitly stated
    want_gender = _normalize_gender(str(variant_specs.get("gender") or ""))
    if want_gender in ("mens", "womens"):
        other = "womens" if want_gender == "mens" else "mens"
        has_other = any(re.search(pat, hay) for pat in _GENDER_GROUPS[other])
        has_want = any(re.search(pat, hay) for pat in _GENDER_GROUPS[want_gender])
        if has_other and not has_want:
            return False, f"variant_gender_mismatch:{other}"

    # 4. Apparel size constraint: hard-reject if a conflicting explicit size appears
    want_size_raw = str(variant_specs.get("size") or "").strip()
    if want_size_raw:
        want_size = _normalize_size(want_size_raw)
        if want_size in _SIZE_SYNONYMS:
            has_want_sz = any(re.search(pat, hay) for pat in _SIZE_SYNONYMS[want_size])
            if not has_want_sz:
                for sz_key, pats in _SIZE_SYNONYMS.items():
                    if sz_key == want_size:
                        continue
                    if any(re.search(pat, hay) for pat in pats):
                        return False, f"variant_size_mismatch:{sz_key}"
        else:
            # Numeric shoe/waist size (e.g. "10.5", "32x32")
            want_pat = rf"\b(?:size\s*|sz\s*)?{re.escape(want_size)}\b"
            if not re.search(want_pat, hay):
                # Only reject if another explicit "size X" is present
                m_other = re.search(r"\b(?:size|sz)\s+([0-9]{1,2}(?:\.5)?(?:x[0-9]{2})?)\b", hay)
                if m_other and m_other.group(1).lower() != want_size:
                    return False, f"variant_size_mismatch:{m_other.group(1)}"

    # 5. Color preference: hard-reject only if an explicit different color is stated and no preferred color matches
    raw_colors = variant_specs.get("colors") or []
    if isinstance(raw_colors, str):
        raw_colors = [c.strip() for c in raw_colors.split(",") if c.strip()]
    want_colors = [str(c).strip().lower() for c in raw_colors if str(c).strip()]
    if want_colors:
        has_want_color = any(_contains_term(hay, c) for c in want_colors)
        if not has_want_color:
            for known in _KNOWN_COLORS:
                if known in want_colors:
                    continue
                if _contains_term(hay, known):
                    return False, f"variant_color_mismatch:{known}"

    return True, ""


_SERVER_ECC_RE = re.compile(
    r"\b(?:rdimm|lrdimm|ecc|server\s+(?:memory|ram)|4drx4|2rx4|pc[45]-\d{4}[ptv]|m386a\w+|m393a\w+|hmaa8gl\w+)\b",
    re.I,
)
_KIT_GEOM_RE = re.compile(r"\b(\d+)\s*x\s*(\d+)\s*gb\b", re.I)
_ALT_KIT_GEOM_RE = re.compile(r"\b(\d+)\s*gb\b.{0,80}?\bx\s*(\d+)\b", re.I)
_CAP_GB_RE = re.compile(r"\b(\d+)\s*gb\b", re.I)
_RAM_DDR4_SPEED_RE = re.compile(
    r"\b(?:ddr4[-\s]?(\d{4})|(\d{4})\s*mhz|pc4[-\s]?(\d{5}))\b",
    re.I,
)
_RAM_DDR5_SPEED_RE = re.compile(
    r"\b(?:ddr5[-\s]?(\d{4})|(\d{4})\s*mhz|pc5[-\s]?(\d{5}))\b",
    re.I,
)
_RAM_CL_RE = re.compile(r"\bcl?\s*(\d{2})\b", re.I)


_KNOWN_PRODUCT_BRANDS = (
    "holley",
    "msd",
    "aeromotive",
    "dewitts",
    "milwaukee",
    "dewalt",
    "makita",
    "borla",
    "moroso",
    "malwood",
    "tremec",
    "arc'teryx",
    "arcteryx",
    "cyberpower",
    "revopoint",
    "edelbrock",
    "weber",
    "apple",
    "sony",
    "asus",
    "g.skill",
    "corsair",
    "crucial",
)
_CLONE_PHRASE_RE = re.compile(
    r"\b(?:knock[-\s]?off|replica|clone|unbranded|generic|oem\s+style|4150\s+style|"
    r"style\s+(?:carburetor|carb|double\s+pumper|replacement)|aftermarket\s+replacement)\b",
    re.I,
)


_COMPOUND_MODEL_MODIFIER_RE = re.compile(
    r"\b([a-z0-9]{2,14})\s+(pro|ultra|max|oled|slim|mini|lite|ti|super|xtx|xt)\b"
)
_COMPOUND_SKIP_BASES = frozenset(
    {"for", "with", "and", "the", "new", "used", "best", "any", "real", "or", "in", "on", "to"}
)
_COMPOUND_BASE_ALIASES = {
    "ps5": ("ps5", "playstation 5", "playstation5"),
    "ps4": ("ps4", "playstation 4", "playstation4"),
}
_HARDWARE_DEVICE_RE = re.compile(
    r"\b(?:ps5|playstation\s*5|ps4|xbox\s*series|nintendo\s*switch|switch\s*(?:2|oled)|"
    r"steam\s*deck|rog\s*ally|quest\s*3|mac\s*mini|macbook|ipad|iphone|rtx\s*\d{4}|console)\b"
)
_MEDIA_WANTS_RE = re.compile(
    r"\b(?:game|edition|disc|cartridge|dlc|code|steelbook|controller|headset|case|stand|cover)\b"
)
_MEDIA_SOFTWARE_REJECT_TERMS = (
    "region free",
    "ntsc",
    "pal",
    "esrb",
    "pegi",
    "cero",
    "steelbook",
    "collector's edition",
    "collectors edition",
    "deluxe edition",
    "standard edition",
    "ultimate edition",
    "game of the year",
    "goty",
    "disc only",
    "cartridge only",
    "game only",
    "digital code",
    "download code",
    "redeem code",
    "season pass",
    "expansion pass",
    "video game",
    "ps5 game",
    "ps4 game",
    "xbox game",
    "switch game",
    "sealed game",
    "carrying case",
    "travel case",
    "dust cover",
    "faceplate",
    "controller grip",
    "thumbstick",
    "charging station",
    "charging dock",
    "vertical stand",
    "cooling stand",
    "screen protector",
    "tempered glass",
)


def _check_compound_model_phrase_guard(hay: str, item_text_lc: str) -> Optional[str]:
    """Require adjacent base+tier model phrases (e.g. 'ps5 pro', not 'baseball pro ps5')."""
    for m in _COMPOUND_MODEL_MODIFIER_RE.finditer(item_text_lc):
        base, mod = m.group(1), m.group(2)
        if base in _COMPOUND_SKIP_BASES:
            continue
        aliases = _COMPOUND_BASE_ALIASES.get(base, (base,))
        matched = any(
            re.search(rf"\b{re.escape(alias)}[-\s]*{re.escape(mod)}\b", hay)
            for alias in aliases
        )
        if not matched:
            return f"missing_compound_model:{base} {mod}"
    return None


def _check_hardware_vs_media_guard(title_lc: str, hay: str, item_text_lc: str) -> Optional[str]:
    """Reject video games, software, codes, and device accessories when a hardware device is wanted."""
    if not _HARDWARE_DEVICE_RE.search(item_text_lc):
        return None
    if _MEDIA_WANTS_RE.search(item_text_lc):
        return None
    check_text = title_lc or hay
    for term in _MEDIA_SOFTWARE_REJECT_TERMS:
        if term not in item_text_lc and _contains_term(check_text, term):
            return f"media_or_game_not_hardware:{term}"
    return None


_PC_PLATFORM_RE = re.compile(
    r"\b(?:steam|steam\s*key|pc\s*key|cd\s*key|pc\s*-\s*dlc|epic\s*games|gog|pc\s*download|for\s+steam|pc\s+game)\b"
)
_CONSOLE_PLATFORM_RE = re.compile(
    r"\b(ps5|ps4|playstation\s*[45]?|xbox(?:\s*(?:one|series\s*[xs]))?|nintendo\s*switch|switch\s*2)\b"
)


def _check_gaming_platform_guard(title_lc: str, hay: str, item_text_lc: str) -> Optional[str]:
    """Reject console versions when a PC/Steam game/DLC is wanted, and vice versa."""
    wants_pc = bool(_PC_PLATFORM_RE.search(item_text_lc) or re.search(r"\bpc\b", item_text_lc))
    wants_console = bool(_CONSOLE_PLATFORM_RE.search(item_text_lc))
    if wants_pc and not wants_console:
        m_con = _CONSOLE_PLATFORM_RE.search(title_lc or hay)
        if m_con and not re.search(r"\b(?:pc|steam)\b", title_lc or hay):
            return f"wrong_platform:{m_con.group(1).strip()}"
    elif wants_console and not wants_pc:
        if _PC_PLATFORM_RE.search(title_lc or hay) and not _CONSOLE_PLATFORM_RE.search(title_lc or hay):
            return "wrong_platform:pc_steam"
    return None


def _check_authenticity_guards(hay: str, item_text_lc: str) -> Optional[str]:
    """Reject non-genuine clones, 'style' replicas, and 'for <brand>' knock-offs."""
    wants_clone = any(
        t in item_text_lc for t in ("clone", "replica", "knockoff", "knock-off", "style", "aftermarket", "generic")
    )
    if wants_clone:
        return None
    m_clone = _CLONE_PHRASE_RE.search(hay)
    if m_clone:
        return f"non_genuine_or_clone:{m_clone.group(0).lower()}"
    for brand in _KNOWN_PRODUCT_BRANDS:
        if brand in item_text_lc:
            if re.search(rf"\b(?:for|fits|replaces|compatible\s+with)\s+{re.escape(brand)}\b", hay):
                return f"non_genuine_for_brand:{brand}"
            if re.search(rf"\b{re.escape(brand)}\s+(?:\w+\s+)?style\b", hay):
                return f"non_genuine_style:{brand}"
    return None


def _check_kit_and_memory_guards(hay: str, item_text_lc: str, title_lc: str = "") -> Optional[str]:
    """Reject mismatched kit geometries (e.g. 4x16GB when 2x32GB wanted) and server/ECC RAM."""
    req_geom = _KIT_GEOM_RE.search(item_text_lc)
    if req_geom:
        req_count, req_size = int(req_geom.group(1)), int(req_geom.group(2))
        found_geoms = [(int(m.group(1)), int(m.group(2))) for m in _KIT_GEOM_RE.finditer(hay)]
        for m in _ALT_KIT_GEOM_RE.finditer(hay):
            found_geoms.append((int(m.group(2)), int(m.group(1))))
        if found_geoms and (req_count, req_size) not in found_geoms:
            c0, s0 = found_geoms[0]
            return f"wrong_kit_geometry:{c0}x{s0}gb"

    is_ram = any(t in item_text_lc for t in ("ddr4", "ddr5", "udimm", "ram"))
    if is_ram and title_lc:
        # If the item specifies a total RAM capacity (e.g. 64GB) and the listing title
        # states a different capacity (e.g. 16GB) without matching the kit or total, reject.
        req_caps = [int(m.group(1)) for m in _CAP_GB_RE.finditer(item_text_lc)]
        if req_caps:
            total_req_gb = max(req_caps)
            title_caps = [int(m.group(1)) for m in _CAP_GB_RE.finditer(title_lc)]
            title_geoms = [(int(m.group(1)), int(m.group(2))) for m in _KIT_GEOM_RE.finditer(title_lc)]
            has_matching_geom = bool(req_geom and (int(req_geom.group(1)), int(req_geom.group(2))) in title_geoms)
            if title_caps and total_req_gb not in title_caps and not has_matching_geom:
                return f"wrong_capacity:{title_caps[0]}gb"
    cleaned_req = re.sub(r"\b(?:non|not|no)[-\s]+ecc\b", "", item_text_lc)
    wants_server = bool(
        re.search(r"\b(?:ecc|rdimm|lrdimm|server|registered)\b", cleaned_req)
    )
    if is_ram and not wants_server:
        m_ecc = _SERVER_ECC_RE.search(hay)
        if m_ecc:
            return f"server_or_ecc_memory:{m_ecc.group(0).lower()}"
    return None


def _spec_quality_adjustment(hay: str, item_text_lc: str) -> Tuple[float, str]:
    """Return (score_delta, label) so higher-spec items outrank slower ones at equal price."""
    delta = 0.0
    notes: List[str] = []

    if "ddr4" in item_text_lc:
        speed = 0
        for m in _RAM_DDR4_SPEED_RE.finditer(hay):
            if m.group(1):
                speed = max(speed, int(m.group(1)))
            elif m.group(2):
                cand = int(m.group(2))
                if 1600 <= cand <= 5400:
                    speed = max(speed, cand)
            elif m.group(3):
                pc = int(m.group(3))
                if pc >= 28800:
                    speed = max(speed, 3600)
                elif pc >= 25600:
                    speed = max(speed, 3200)
                elif pc >= 21300:
                    speed = max(speed, 2666)
                elif pc >= 19200:
                    speed = max(speed, 2400)
        if speed >= 3600:
            delta += 6.0
            notes.append(f"DDR4-{speed} (+6 spec)")
        elif speed >= 3200:
            delta += 3.0
            notes.append(f"DDR4-{speed} (+3 spec)")
        elif 2933 <= speed < 3200:
            delta += 0.5
        elif 2600 <= speed < 2933:
            delta -= 2.5
            notes.append(f"DDR4-{speed} (-2.5 spec)")
        elif 1600 <= speed < 2600:
            delta -= 6.0
            notes.append(f"DDR4-{speed} (-6 spec)")

        cl_m = _RAM_CL_RE.search(hay)
        if cl_m:
            cl = int(cl_m.group(1))
            if 10 <= cl <= 14:
                delta += 2.0
                notes.append(f"CL{cl}")
            elif 15 <= cl <= 16:
                delta += 1.0
                notes.append(f"CL{cl}")
            elif 20 <= cl <= 30:
                delta -= 2.0
                notes.append(f"CL{cl}")

    elif "ddr5" in item_text_lc:
        speed = 0
        for m in _RAM_DDR5_SPEED_RE.finditer(hay):
            if m.group(1):
                speed = max(speed, int(m.group(1)))
            elif m.group(2):
                cand = int(m.group(2))
                if 4000 <= cand <= 9600:
                    speed = max(speed, cand)
            elif m.group(3):
                pc = int(m.group(3))
                if pc >= 51200:
                    speed = max(speed, 6400)
                elif pc >= 48000:
                    speed = max(speed, 6000)
                elif pc >= 44800:
                    speed = max(speed, 5600)
        if speed >= 6400:
            delta += 6.0
            notes.append(f"DDR5-{speed} (+6 spec)")
        elif speed >= 6000:
            delta += 4.0
            notes.append(f"DDR5-{speed} (+4 spec)")
        elif speed >= 5600:
            delta += 1.5
        elif 4000 <= speed < 5400:
            delta -= 4.0
            notes.append(f"DDR5-{speed} (-4 spec)")

        cl_m = _RAM_CL_RE.search(hay)
        if cl_m:
            cl = int(cl_m.group(1))
            if 24 <= cl <= 30:
                delta += 2.0
                notes.append(f"CL{cl}")
            elif 31 <= cl <= 36:
                delta += 0.5
            elif cl >= 42:
                delta -= 2.0
                notes.append(f"CL{cl}")

    return delta, ", ".join(notes)


def evaluate_listing(
    raw: RawListing,
    item: WatchItem,
    settings: Settings,
) -> EvaluationResult:
    """Deterministically evaluate scam/junk, keyword, geo, bundle, and price criteria."""
    is_stock_watch = getattr(item, "watch_mode", "deal") == "in_stock" or raw.provider == "stock_page"
    if raw.price_usd is None and not is_stock_watch:
        return EvaluationResult(False, 0.0, 0.0, "missing_price")
    if not getattr(raw, "shipping_known", True) and not is_stock_watch:
        return EvaluationResult(False, float(raw.price_usd or 0.0), 0.0, "shipping_unknown")

    price = float(raw.price_usd or 0.0)
    shipping = float(raw.shipping_usd or 0.0)
    promo_note = ""
    raw_dom = domain_of(raw.url)
    if raw_dom:
        for tr in item.trusted_retailers or []:
            if not isinstance(tr, dict):
                continue
            tr_dom = str(tr.get("domain") or "").strip().lower().removeprefix("www.")
            if tr_dom and (raw_dom == tr_dom or raw_dom.endswith(f".{tr_dom}")):
                raw_pct = tr.get("promo_pct")
                code = str(tr.get("coupon_code") or "").strip()
                if raw_pct:
                    try:
                        pct = float(raw_pct)
                        if pct > 1.0:
                            pct = pct / 100.0
                        if 0.0 < pct < 0.75:
                            price = round(price * (1.0 - pct), 2)
                            promo_note = f"promo {code or 'code'} -{int(round(pct * 100))}%"
                    except (TypeError, ValueError):
                        pass
                elif code:
                    promo_note = f"coupon: {code}"
                break
    landed = round(price + shipping, 2)

    if not is_stock_watch and (price <= 1.0 or int(round(price)) in _PLACEHOLDER_PRICES):
        return EvaluationResult(False, landed, 0.0, "placeholder_or_scam_price")

    baseline_usd = getattr(item, "retail_baseline_usd", None)
    if not is_stock_watch and baseline_usd is not None and float(baseline_usd) >= 50.0:
        is_new_cond = (raw.condition or "").strip().lower() == "new"
        floor_pct = 0.28 if (is_new_cond and float(baseline_usd) >= 100.0) else 0.18
        min_sane_price = round(float(baseline_usd) * floor_pct, 2)
        if landed < min_sane_price:
            return EvaluationResult(
                False,
                landed,
                0.0,
                f"below_sane_price_floor:${landed:.2f}<${min_sane_price:.2f}",
            )

    title = (raw.title or "").strip()
    if not title:
        return EvaluationResult(False, landed, 0.0, "missing_title")

    if raw.provider != "stock_page":
        url_slug = re.sub(r"[-_/]+", " ", urlparse(raw.url or "").path).lower()
        hay = f"{title} {raw.description or ''} {url_slug}".lower()

        if (raw.market_type or "").lower() != "retail":
            for term in _CLASSIFIED_WTB_TERMS:
                if _contains_term(hay, term):
                    return EvaluationResult(False, landed, 0.0, f"universal_negative:{term.strip()}")

        for term in _UNIVERSAL_NEGATIVE_TERMS:
            if _contains_term(hay, term):
                return EvaluationResult(False, landed, 0.0, f"universal_negative:{term.strip()}")

        item_text_lc = f"{getattr(item, 'name', '')} {getattr(item, 'raw_request', '')}".lower()
        for acc_term in _ACCESSORY_PART_TERMS:
            if acc_term not in item_text_lc and _contains_term(hay, acc_term):
                return EvaluationResult(False, landed, 0.0, f"accessory_or_part:{acc_term}")

        km_err = _check_kit_and_memory_guards(hay, item_text_lc, title_lc=title.lower())
        if km_err:
            return EvaluationResult(False, landed, 0.0, km_err)

        auth_err = _check_authenticity_guards(hay, item_text_lc)
        if auth_err:
            return EvaluationResult(False, landed, 0.0, auth_err)

        cmp_err = _check_compound_model_phrase_guard(hay, item_text_lc)
        if cmp_err:
            return EvaluationResult(False, landed, 0.0, cmp_err)

        hw_err = _check_hardware_vs_media_guard(title.lower(), hay, item_text_lc)
        if hw_err:
            return EvaluationResult(False, landed, 0.0, hw_err)

        plat_err = _check_gaming_platform_guard(title.lower(), hay, item_text_lc)
        if plat_err:
            return EvaluationResult(False, landed, 0.0, plat_err)

        for neg in item.negative_keywords or []:
            if _contains_term(hay, str(neg)):
                return EvaluationResult(False, landed, 0.0, f"negative_keyword:{neg}")

        if not _matches_required_tokens(hay, item.required_tokens or []):
            return EvaluationResult(False, landed, 0.0, "missing_required_token")

        v_ok, v_reason = matches_variant_specs(hay, getattr(item, "variant_specs", None))
        if not v_ok:
            return EvaluationResult(False, landed, 0.0, v_reason)

        spec = getattr(item, "structured_spec", None)
        if isinstance(spec, dict) and spec:
            for ex in spec.get("excludes") or []:
                ex_s = str(ex or "").strip()
                if ex_s and _contains_term(hay, ex_s):
                    return EvaluationResult(False, landed, 0.0, f"negative_keyword:{ex_s}")
            if str(spec.get("condition_floor") or "").lower() == "new":
                cond_lc = (raw.condition or "").strip().lower()
                if cond_lc in ("used", "pre-owned", "for parts", "refurbished"):
                    return EvaluationResult(False, landed, 0.0, f"condition_below_floor:{cond_lc}")
            if spec.get("must_be_genuine") and spec.get("brand"):
                brand_lc = str(spec["brand"]).strip().lower()
                if brand_lc and brand_lc not in hay:
                    return EvaluationResult(False, landed, 0.0, f"non_genuine_or_clone:missing_{brand_lc}")
    else:
        hay = f"{title} {raw.description or ''}".lower()

    if raw.distance_miles is not None and item.radius_miles:
        if raw.distance_miles > item.radius_miles * 1.15:
            return EvaluationResult(False, landed, 0.0, "outside_radius")

    if getattr(item, "watch_mode", "deal") == "in_stock":
        if raw.provider != "stock_page" and not getattr(raw, "is_verified", True):
            return EvaluationResult(False, landed, 0.0, "unverified_availability_in_stock")
        is_retail_cand = raw.market_type == "retail" or raw.condition == "new"
        cap = (
            item.new_deal_target_usd
            if is_retail_cand
            else (item.used_deal_target_usd or item.new_deal_target_usd)
        )
        if cap is not None and landed > float(cap):
            return EvaluationResult(
                False,
                landed,
                0.0,
                f"above_target:${landed:.2f}>${float(cap):.2f}",
                effective_target_usd=float(cap),
            )
        reason_str = f"IN STOCK at ${landed:.2f}" if landed > 0 else "IN STOCK"
        return EvaluationResult(
            True,
            landed,
            95.0,
            reason_str,
            effective_target_usd=float(cap) if cap is not None else None,
        )

    is_retail = raw.market_type == "retail" or raw.condition == "new"
    base_target = item.new_deal_target_usd if is_retail else item.used_deal_target_usd
    if base_target is None:
        base_target = item.used_deal_target_usd or item.new_deal_target_usd
    if base_target is None and item.retail_baseline_usd:
        base_target = round(item.retail_baseline_usd * (0.85 if is_retail else 0.70), 2)

    bundle_bonus = 0.0
    matched_bundle_names: List[str] = []
    for comp in item.bundle_components or []:
        if not isinstance(comp, dict):
            continue
        comp_tokens = comp.get("tokens") or []
        if comp_tokens and any(_contains_term(hay, str(t)) for t in comp_tokens):
            val = comp.get("new_value_usd") if is_retail else comp.get("used_value_usd")
            if val is None:
                val = comp.get("used_value_usd") or comp.get("new_value_usd") or 0.0
            bundle_bonus += float(val)
            matched_bundle_names.append(str(comp.get("name") or "Bundle item"))

    effective_target = round((base_target or 0.0) + bundle_bonus, 2) if base_target else None
    matched_bundle = bool(matched_bundle_names)

    if effective_target is not None and effective_target > 0:
        if landed > effective_target:
            ratio = (effective_target / landed) * 45.0
            return EvaluationResult(
                False,
                landed,
                round(min(49.0, max(0.0, ratio)), 1),
                f"above_target:${landed:.2f}>${effective_target:.2f}",
                matched_bundle=matched_bundle,
                matched_bundle_names=matched_bundle_names,
                effective_target_usd=effective_target,
            )
        pct_under = (effective_target - landed) / effective_target
        score = round(min(100.0, max(55.0, 55.0 + pct_under * 90.0)), 1)
    else:
        score = 60.0

    spec_delta, spec_note = _spec_quality_adjustment(
        hay, f"{getattr(item, 'name', '')} {getattr(item, 'raw_request', '')}".lower()
    )
    if spec_delta:
        score = round(min(100.0, max(50.0, score + spec_delta)), 1)

    reason_parts = []
    if effective_target:
        pct = ((effective_target - landed) / effective_target) * 100.0
        reason_parts.append(f"${landed:.0f} ({pct:.0f}% under ${effective_target:.0f} target)")
    else:
        reason_parts.append(f"${landed:.0f} landed")
    if spec_note:
        reason_parts.append(spec_note)
    if shipping > 0:
        reason_parts.append(f"${price:.2f} + ${shipping:.2f} ship")
    if matched_bundle:
        reason_parts.append(f"includes {' + '.join(matched_bundle_names)}")
    if promo_note:
        reason_parts.append(promo_note)
    if raw.distance_miles is not None:
        reason_parts.append(f"{raw.distance_miles:.1f} mi away")

    breakdown = {
        "reasons": reason_parts,
        "spec_note": spec_note or "",
        "spec_delta": spec_delta,
        "effective_target_usd": effective_target,
        "landed_cost_usd": landed,
    }

    return EvaluationResult(
        True,
        landed,
        score,
        "; ".join(reason_parts),
        matched_bundle=matched_bundle,
        matched_bundle_names=matched_bundle_names,
        effective_target_usd=effective_target,
        score_breakdown=breakdown,
    )


async def vet_deal_with_ai(
    raw: RawListing,
    item: WatchItem,
    eval_res: EvaluationResult,
    settings: Settings,
) -> EvaluationResult:
    """Optionally sanity-check a candidate deal with Ollama (fast fallback on timeout)."""
    if not eval_res.passed or raw.provider == "stock_page" or getattr(item, "watch_mode", "deal") == "in_stock":
        return eval_res
    sys_prompt = (
        "You verify marketplace/retail deal matches. Reply ONLY with JSON: "
        '{"is_match": true|false, "note": "concise 1-sentence reason"}. '
        "Reject non-genuine knock-offs, clones, 'style' replicas, 'for <brand>' / 'compatible with <brand>' aftermarket copies when a specific brand is requested, "
        "video games/software/DLC/digital codes/media when a console or hardware device is wanted (e.g. a PS5 game with 'Pro' in the title is NOT a PS5 Pro console), "
        "accessories-only, manuals, wrong CPU/GPU/SoC architectures (e.g. x86 AMD Ryzen or Intel when NVIDIA RTX Spark/N1X/ARM is wanted), wrong memory/storage tiers, wrong vehicle/model variants, or marketing overview/review pages."
    )
    is_steep_outlier = bool(
        item.retail_baseline_usd
        and item.retail_baseline_usd > 0
        and eval_res.landed_cost_usd <= float(item.retail_baseline_usd) * 0.45
    )
    outlier_warning = (
        f"\nWARNING: Landed price (${eval_res.landed_cost_usd:.2f}) is >55% below MSRP "
        f"(${item.retail_baseline_usd:.2f}). Reject unless clearly the complete main product."
        if is_steep_outlier
        else ""
    )
    user_prompt = (
        f"Wanted Item: {item.name} ({item.raw_request})\n"
        f"Negative keywords: {item.negative_keywords}\n"
        f"Candidate Title: {raw.title}\n"
        f"Source: {raw.provider} | Condition: {raw.condition} | Landed: ${eval_res.landed_cost_usd:.2f}\n"
        f"Description: {(raw.description or '')[:350]}"
        f"{outlier_warning}"
    )
    with ai_feature_scope("deal_vetting"):
        res = await chat_json(sys_prompt, user_prompt, settings, timeout_seconds=15)
    if not res:
        if is_steep_outlier:
            return EvaluationResult(
                False,
                eval_res.landed_cost_usd,
                eval_res.deal_score,
                (
                    f"unverified_steep_discount:${eval_res.landed_cost_usd:.2f}"
                    f"_vs_${float(item.retail_baseline_usd):.2f}_msrp"
                ),
                matched_bundle=eval_res.matched_bundle,
                matched_bundle_names=eval_res.matched_bundle_names,
                effective_target_usd=eval_res.effective_target_usd,
            )
        return eval_res
    if res.get("is_match") is False:
        note = str(res.get("note") or "ai_rejected_mismatch")[:200]
        return EvaluationResult(
            False,
            eval_res.landed_cost_usd,
            eval_res.deal_score,
            f"ai_rejected:{note}",
            matched_bundle=eval_res.matched_bundle,
            matched_bundle_names=eval_res.matched_bundle_names,
            effective_target_usd=eval_res.effective_target_usd,
        )
    ai_note = str(res.get("note") or "").strip()
    if ai_note:
        return EvaluationResult(
            True,
            eval_res.landed_cost_usd,
            eval_res.deal_score,
            f"{eval_res.reason} — {ai_note[:160]}",
            matched_bundle=eval_res.matched_bundle,
            matched_bundle_names=eval_res.matched_bundle_names,
            effective_target_usd=eval_res.effective_target_usd,
        )
    return eval_res


def should_notify(
    existing: Optional[Listing],
    new_landed_cost: float,
    eval_res: EvaluationResult,
    settings: Settings,
    now: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """Enforce zero-duplicate alerting, quiesce rules, and >=10% price drop re-alerts."""
    if not eval_res.passed:
        return False, eval_res.reason

    current_now = now or utcnow()
    if existing is None or existing.state in ("new", "ignored", "out_of_stock"):
        reason = "back_in_stock" if (existing is not None and existing.state == "out_of_stock") or eval_res.reason.startswith("IN STOCK") else "new_deal"
        return True, reason

    if existing.state in (
        "quiesced_distance",
        "quiesced_wrong_item",
        "quiesced_expired",
        "quiesced_false_positive",
        "bought",
    ):
        return False, f"suppressed_{existing.state}"

    if existing.state == "quiesced_timing":
        if existing.snooze_until and current_now < existing.snooze_until:
            return False, "snoozed"
        return True, "snooze_expired"

    if existing.state in ("notified", "quiesced_price", "great_deal"):
        ref_price = (
            existing.last_notified_price_usd
            if existing.last_notified_price_usd is not None
            else existing.landed_cost_usd
        )
        threshold = ref_price * (1.0 - settings.price_drop_realert_pct)
        if ref_price > 0 and new_landed_cost > 0 and new_landed_cost <= threshold:
            return True, "price_drop"
        return False, "already_notified_no_drop"

    return False, f"unhandled_state:{existing.state}"

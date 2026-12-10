"""Reddit classifieds & swap/deal subreddit search provider with freshness, sold, and vendor-link gates."""

import hashlib
import logging
import re
import time
from typing import Dict, List, Optional
from urllib.parse import urlencode

import httpx

from argos.config import Settings
from argos.models import WatchItem
from argos.providers.base import BaseProvider, ProviderCapabilities, ProviderResult, RawListing
from argos.providers.link_resolver import clean_retailer_url, domain_of, is_non_retail_source_url
from argos.providers.registry import register_provider
from argos.providers.web_search import search_web

logger = logging.getLogger(__name__)

_REDDIT_UA = "linux:argos-deal-monitor:0.2.1 (homelab price watcher)"
_REDDIT_DIRECT_COOLDOWN_UNTIL: float = 0.0

MAX_SECONDHAND_AGE_DAYS = 14
MAX_RETAIL_DEAL_AGE_DAYS = 7

_RETAIL_DEAL_SUBS = frozenset(
    {
        "buildapcsales",
        "gundeals",
        "deals",
        "frugalmalefashion",
        "bapcsalescanada",
        "consoledeals",
        "nintendoswitchdeals",
        "legodeal",
        "gamedeals",
        "laptopdeals",
        "buildapcsalesuk",
    }
)

_IMAGE_AND_CHAT_HOSTS = frozenset(
    {
        "reddit.com",
        "redd.it",
        "i.redd.it",
        "v.redd.it",
        "imgur.com",
        "i.imgur.com",
        "flickr.com",
        "gyazo.com",
        "ibb.co",
        "postimg.cc",
        "discord.gg",
        "discord.com",
        "paypal.com",
        "paypal.me",
        "venmo.com",
        "timestamp.com",
        "imgbb.com",
        "heatware.com",
    }
)

_DEAD_FLAIR_RE = re.compile(
    r"\b(?:sold|closed|expired|complete|completed|ended|dead|oos|out\s+of\s+stock|no\s+longer\s+available)\b",
    re.I,
)
_SOLD_POST_RE = re.compile(
    r"(?:\[\s*sold\s*\]|\(\s*sold\s*\)|\bsold\s+to\b|\ball\s+sold\b|"
    r"\bitem\s+(?:is|has\s+been)\s+sold\b|\b(?:deal|offer)\s+(?:is\s+)?(?:dead|expired)\b|"
    r"\bno\s+longer\s+available\b|\bcurrently\s+unavailable\b|\bout\s+of\s+stock\b|"
    r"\bpending\s+(?:sale|pickup|payment)\b|\bstatus\s*:\s*(?:sold|closed|expired)\b)",
    re.I,
)
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\"']+", re.I)
_POST_ID_RE = re.compile(r"reddit\.com/r/[^/]+/comments/([a-z0-9]+)/", re.I)
_STRIKETHROUGH_RE = re.compile(r"~~[^~]*~~")


def _strip_strikethrough(text: str) -> str:
    return _STRIKETHROUGH_RE.sub(" ", text or "")


def _extract_asking_price(title: str, selftext: str = "") -> Optional[float]:
    for txt in (_strip_strikethrough(title), _strip_strikethrough((selftext or "")[:800])):
        m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", txt or "")
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if 5.0 <= val <= 50000.0:
                    return round(val, 2)
            except ValueError:
                continue
    return None


def _is_external_retail_url(url: str) -> bool:
    u = (url or "").strip()
    if not u.startswith(("http://", "https://")):
        return False
    dom = domain_of(u)
    if not dom:
        return False
    if any(dom == h or dom.endswith(f".{h}") for h in _IMAGE_AND_CHAT_HOSTS):
        return False
    if is_non_retail_source_url(u):
        return False
    return True


def _extract_retail_url(post: dict, selftext: str) -> str:
    for cand in (post.get("url_overridden_by_dest"), post.get("url")):
        u = str(cand or "").strip()
        if _is_external_retail_url(u):
            return clean_retailer_url(u)
    for m in _URL_RE.finditer(selftext or ""):
        u = m.group(0).rstrip(".,);]")
        if _is_external_retail_url(u):
            return clean_retailer_url(u)
    return ""


def _is_stale_or_dead_post(
    post: dict,
    *,
    now_ts: float,
    require_timestamp: bool,
    sub_name: str,
) -> bool:
    if post.get("archived") is True or post.get("locked") is True:
        return True
    if post.get("removed_by_category"):
        return True

    sub_lower = sub_name.lower().removeprefix("r/")
    is_retail_sub = sub_lower in _RETAIL_DEAL_SUBS
    if is_retail_sub and (post.get("over_18") is True or post.get("spoiler") is True):
        return True

    flair = str(post.get("link_flair_text") or "").strip()
    if flair and _DEAD_FLAIR_RE.search(flair):
        return True

    selftext = str(post.get("selftext") or "").strip()
    if selftext.lower() in ("[deleted]", "[removed]"):
        return True

    raw_ts = post.get("created_utc")
    if raw_ts is None:
        if require_timestamp:
            return True
    else:
        try:
            created = float(raw_ts)
        except (TypeError, ValueError):
            return True
        max_days = MAX_RETAIL_DEAL_AGE_DAYS if is_retail_sub else MAX_SECONDHAND_AGE_DAYS
        age = now_ts - created
        if age > max_days * 86400 or age < -3600:
            return True

    title = str(post.get("title") or "")
    if _SOLD_POST_RE.search(title) or _SOLD_POST_RE.search(selftext[:1200]):
        return True
    if not _extract_asking_price(title, selftext):
        # All extracted prices were struck-through (~~$...~~) or missing
        return True
    return False


def _build_reddit_listing(
    *,
    post: Optional[dict] = None,
    title: str,
    selftext: str,
    url: str,
    ext_id: str,
    subreddit: str,
    now_ts: Optional[float] = None,
    require_timestamp: bool = False,
) -> Optional[RawListing]:
    clean_title = (title or "").strip()
    if not clean_title:
        return None
    lower = clean_title.lower()
    if any(tag in lower for tag in ("[wtb]", "wtb:", "looking for", "[iso]")):
        return None

    sub_clean = (subreddit or "reddit").strip()
    if sub_clean != "reddit" and not sub_clean.startswith("r/"):
        sub_clean = f"r/{sub_clean}"
    sub_lower = sub_clean.lower().removeprefix("r/")

    post_obj = dict(post or {})
    post_obj.setdefault("title", clean_title)
    post_obj.setdefault("selftext", selftext)
    if _is_stale_or_dead_post(
        post_obj,
        now_ts=now_ts if now_ts is not None else time.time(),
        require_timestamp=require_timestamp,
        sub_name=sub_clean,
    ):
        return None

    price = _extract_asking_price(clean_title, selftext)
    if price is None:
        return None

    retail_url = _extract_retail_url(post_obj, selftext)
    is_retail_sub = sub_lower in _RETAIL_DEAL_SUBS
    is_swap_post = any(
        tok in lower for tok in ("[wts]", "(wts)", "wts:", "[h]", "for sale", "fs:", "[fs]")
    )

    # Retail-deal threads or posts linking to an external retailer must verify at that retailer.
    if is_retail_sub or (retail_url and not is_swap_post):
        if not retail_url:
            return None
        retail_dom = domain_of(retail_url) or sub_clean
        return RawListing(
            provider="reddit_classifieds",
            external_id=ext_id or hashlib.sha1(retail_url.encode("utf-8")).hexdigest()[:16],
            url=retail_url,
            title=clean_title[:250],
            price_usd=price,
            shipping_usd=0.0,
            condition="new",
            description=f"via {sub_clean} | {(selftext or '')[:350]}".strip(" |"),
            location_text=retail_dom,
            market_type="retail",
            is_verified=False,
        )

    if not url:
        return None
    return RawListing(
        provider="reddit_classifieds",
        external_id=ext_id or hashlib.sha1(url.encode("utf-8")).hexdigest()[:16],
        url=url,
        title=clean_title[:250],
        price_usd=price,
        shipping_usd=0.0,
        condition="used",
        description=(selftext or "")[:500],
        location_text=sub_clean,
        market_type="secondhand",
    )


def parse_reddit_search_json(
    payload: dict,
    *,
    now_ts: Optional[float] = None,
    require_timestamp: bool = False,
) -> List[RawListing]:
    """Parse Reddit /search.json payload into current, unsold RawListing objects."""
    children = (payload.get("data") or {}).get("children") or []
    listings: List[RawListing] = []
    seen: set[str] = set()
    ref_ts = now_ts if now_ts is not None else time.time()

    for child in children:
        post = child.get("data") if isinstance(child, dict) else None
        if not isinstance(post, dict):
            continue
        permalink = post.get("permalink") or ""
        url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else (post.get("url") or "")
        ext_id = str(post.get("id") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:16])
        if ext_id in seen:
            continue
        lst = _build_reddit_listing(
            post=post,
            title=post.get("title") or "",
            selftext=post.get("selftext") or "",
            url=url,
            ext_id=ext_id,
            subreddit=post.get("subreddit_name_prefixed") or post.get("subreddit") or "reddit",
            now_ts=ref_ts,
            require_timestamp=require_timestamp,
        )
        if lst:
            seen.add(lst.external_id)
            listings.append(lst)
    return listings


def parse_pullpush_json(
    payload: dict,
    *,
    now_ts: Optional[float] = None,
    require_timestamp: bool = False,
) -> List[RawListing]:
    """Parse PullPush Reddit archive API payload into current, unsold RawListing objects."""
    rows = payload.get("data") or []
    listings: List[RawListing] = []
    seen: set[str] = set()
    ref_ts = now_ts if now_ts is not None else time.time()

    for post in rows:
        if not isinstance(post, dict):
            continue
        permalink = post.get("permalink") or ""
        url = (
            f"https://www.reddit.com{permalink}"
            if permalink.startswith("/")
            else (post.get("full_link") or post.get("url") or "")
        )
        ext_id = str(post.get("id") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:16])
        if ext_id in seen:
            continue
        lst = _build_reddit_listing(
            post=post,
            title=post.get("title") or "",
            selftext=post.get("selftext") or "",
            url=url,
            ext_id=ext_id,
            subreddit=post.get("subreddit") or "reddit",
            now_ts=ref_ts,
            require_timestamp=require_timestamp,
        )
        if lst:
            seen.add(lst.external_id)
            listings.append(lst)
    return listings


@register_provider
class RedditClassifiedsProvider(BaseProvider):
    """Monitors current Reddit swap/classifieds & deal posts with strict age/sold/vendor gates."""

    capabilities = ProviderCapabilities(
        name="reddit_classifieds",
        display_name="Reddit Classifieds & Forums",
        market_type="secondhand",
        supports_geo=False,
        supports_shipping=False,
        requires_api_key=False,
        estimated_cost_per_call_usd=0.0,
        normal_interval_minutes=120,
        hot_interval_minutes=45,
    )

    async def search(self, watch_item: WatchItem, settings: Settings) -> ProviderResult:
        global _REDDIT_DIRECT_COOLDOWN_UNTIL
        queries = (watch_item.search_queries or [watch_item.name])[:2]
        seen: Dict[str, RawListing] = {}
        calls = 0
        now_ts = time.time()

        async with httpx.AsyncClient(
            timeout=15.0,
            follow_redirects=True,
            headers={"User-Agent": _REDDIT_UA},
        ) as client:
            for q in queries:
                parsed: List[RawListing] = []
                if time.monotonic() >= _REDDIT_DIRECT_COOLDOWN_UNTIL:
                    calls += 1
                    params = urlencode(
                        {
                            "q": f"{q} (WTS OR \"for sale\" OR \"[H]\" OR asking)",
                            "sort": "new",
                            "t": "month",
                            "limit": 15,
                        }
                    )
                    url = f"https://www.reddit.com/search.json?{params}"
                    try:
                        resp = await client.get(url)
                        if resp.status_code in (403, 429):
                            _REDDIT_DIRECT_COOLDOWN_UNTIL = time.monotonic() + 1800.0
                        else:
                            resp.raise_for_status()
                            parsed = parse_reddit_search_json(
                                resp.json(), now_ts=now_ts, require_timestamp=True
                            )
                    except Exception as exc:
                        logger.debug("Reddit search %r failed: %s", q, exc)

                if not parsed:
                    calls += 1
                    after_ts = int(now_ts) - MAX_SECONDHAND_AGE_DAYS * 86400
                    try:
                        pp = await client.get(
                            "https://api.pullpush.io/reddit/search/submission/",
                            params={
                                "q": f"{q} WTS",
                                "after": after_ts,
                                "size": 15,
                                "sort": "desc",
                                "sort_type": "created_utc",
                            },
                            timeout=12.0,
                        )
                        if pp.status_code == 200:
                            parsed = parse_pullpush_json(
                                pp.json(), now_ts=now_ts, require_timestamp=True
                            )
                    except Exception as exc:
                        logger.debug("PullPush Reddit search %r failed: %s", q, exc)

                # Search-web fallback: extract Reddit post IDs and verify metadata/age via PullPush ?ids=...
                if not parsed and (settings.searxng_url or settings.serpapi_key):
                    calls += 1
                    try:
                        hits = await search_web(
                            f'site:reddit.com "{q}" WTS "$"', settings, max_results=6
                        )
                        post_ids: List[str] = []
                        for h in hits:
                            h_url = h.get("url") or ""
                            m_id = _POST_ID_RE.search(h_url)
                            if m_id and m_id.group(1) not in post_ids:
                                post_ids.append(m_id.group(1))
                        if post_ids:
                            calls += 1
                            pp_ids = await client.get(
                                "https://api.pullpush.io/reddit/search/submission/",
                                params={"ids": ",".join(post_ids[:10])},
                                timeout=12.0,
                            )
                            if pp_ids.status_code == 200:
                                parsed = parse_pullpush_json(
                                    pp_ids.json(), now_ts=now_ts, require_timestamp=True
                                )
                    except Exception as exc:
                        logger.debug("Reddit search_web fallback %r failed: %s", q, exc)

                for item in parsed:
                    seen.setdefault(item.external_id, item)

        return ProviderResult(listings=list(seen.values()), api_calls=calls)

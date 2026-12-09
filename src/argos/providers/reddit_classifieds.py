"""Reddit classifieds & swap-subreddit search provider (zero-cost JSON feed)."""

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
from argos.providers.registry import register_provider
from argos.providers.web_search import search_web

logger = logging.getLogger(__name__)

_REDDIT_UA = "linux:argos-deal-monitor:0.2.1 (homelab price watcher)"
_REDDIT_DIRECT_COOLDOWN_UNTIL: float = 0.0


def _extract_asking_price(title: str, selftext: str = "") -> Optional[float]:
    for txt in (title, (selftext or "")[:500]):
        m = re.search(r"\$\s*([\d,]+(?:\.\d{1,2})?)", txt or "")
        if m:
            try:
                val = float(m.group(1).replace(",", ""))
                if 5.0 <= val <= 50000.0:
                    return round(val, 2)
            except ValueError:
                continue
    return None


def _build_reddit_listing(
    *,
    title: str,
    selftext: str,
    url: str,
    ext_id: str,
    subreddit: str,
) -> Optional[RawListing]:
    clean_title = (title or "").strip()
    if not clean_title:
        return None
    lower = clean_title.lower()
    if any(tag in lower for tag in ("[wtb]", "wtb:", "looking for", "[iso]")):
        return None
    price = _extract_asking_price(clean_title, selftext)
    if price is None or not url:
        return None
    sub_clean = (subreddit or "reddit").strip()
    if sub_clean != "reddit" and not sub_clean.startswith("r/"):
        sub_clean = f"r/{sub_clean}"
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


def parse_reddit_search_json(payload: dict) -> List[RawListing]:
    """Parse Reddit /search.json payload into secondhand RawListing objects."""
    children = (payload.get("data") or {}).get("children") or []
    listings: List[RawListing] = []
    seen: set[str] = set()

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
            title=post.get("title") or "",
            selftext=post.get("selftext") or "",
            url=url,
            ext_id=ext_id,
            subreddit=post.get("subreddit_name_prefixed") or "reddit",
        )
        if lst:
            seen.add(lst.external_id)
            listings.append(lst)
    return listings


def parse_pullpush_json(payload: dict) -> List[RawListing]:
    """Parse PullPush Reddit archive API payload into secondhand RawListing objects."""
    rows = payload.get("data") or []
    listings: List[RawListing] = []
    seen: set[str] = set()
    for post in rows:
        if not isinstance(post, dict):
            continue
        permalink = post.get("permalink") or ""
        url = f"https://www.reddit.com{permalink}" if permalink.startswith("/") else (post.get("full_link") or post.get("url") or "")
        ext_id = str(post.get("id") or hashlib.sha1(url.encode("utf-8")).hexdigest()[:16])
        if ext_id in seen:
            continue
        lst = _build_reddit_listing(
            title=post.get("title") or "",
            selftext=post.get("selftext") or "",
            url=url,
            ext_id=ext_id,
            subreddit=post.get("subreddit") or "reddit",
        )
        if lst:
            seen.add(lst.external_id)
            listings.append(lst)
    return listings


@register_provider
class RedditClassifiedsProvider(BaseProvider):
    """Monitors Reddit swap/classifieds & enthusiast posts via JSON, PullPush, and Search fallback."""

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
                            parsed = parse_reddit_search_json(resp.json())
                    except Exception as exc:
                        logger.debug("Reddit search %r failed: %s", q, exc)

                if not parsed:
                    calls += 1
                    after_ts = int(time.time()) - 30 * 86400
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
                            parsed = parse_pullpush_json(pp.json())
                    except Exception as exc:
                        logger.debug("PullPush Reddit search %r failed: %s", q, exc)

                if not parsed and (settings.searxng_url or settings.serpapi_key):
                    calls += 1
                    try:
                        hits = await search_web(
                            f'site:reddit.com "{q}" WTS "$"', settings, max_results=6
                        )
                        for h in hits:
                            h_url = h.get("url") or ""
                            if "reddit.com/" not in h_url.lower() or "/comments/" not in h_url.lower():
                                continue
                            lst = _build_reddit_listing(
                                title=h.get("title") or "",
                                selftext=h.get("snippet") or "",
                                url=h_url,
                                ext_id="",
                                subreddit="reddit",
                            )
                            if lst:
                                parsed.append(lst)
                    except Exception as exc:
                        logger.debug("Reddit search_web fallback %r failed: %s", q, exc)

                for item in parsed:
                    seen.setdefault(item.external_id, item)

        return ProviderResult(listings=list(seen.values()), api_calls=calls)

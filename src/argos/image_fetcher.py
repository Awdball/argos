"""Automatic product image discovery, verification, caching, and category fallback SVG."""

import asyncio
import html
import logging
import re
from typing import Any, List, Optional
from urllib.parse import urlparse

import httpx

logger = logging.getLogger(__name__)

_SKIP_URL_TOKENS = (
    ".svg",
    ".gif",
    "logo",
    "favicon",
    "sprite",
    "placeholder",
    "avatar",
    "badge",
    "banner",
)

_BLOCKED_IMAGE_DOMAINS = (
    "dreamstime.com",
    "shutterstock.com",
    "istockphoto.com",
    "gettyimages.com",
    "alamy.com",
    "123rf.com",
    "depositphotos.com",
    "vecteezy.com",
    "freepik.com",
    "slidesharecdn.com",
    "cheggcdn.com",
    "suncatcherstudio.com",
    "egypt-museum.com",
    "pinimg.com",
    "pinterest.com",
)

_IMAGE_STOPWORDS = frozenset(
    {
        "with",
        "from",
        "into",
        "only",
        "tool",
        "pack",
        "home",
        "best",
        "free",
        "shop",
        "sale",
        "part",
        "parts",
        "auto",
        "ford",
        "inch",
        "system",
        "series",
        "edition",
        "universal",
        "complete",
        "direct",
        "mount",
    }
)

_ALLOWED_IMAGE_MIMES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/webp",
    "image/avif",
}


def _looks_like_real_image(data: bytes) -> bool:
    """Reject HTML/XML/JSON error or challenge pages masquerading with an image Content-Type."""
    if len(data) < 12:
        return False
    lead = data.lstrip()[:1]
    if lead in (b"<", b"{"):
        return False
    return True

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def is_valid_candidate_url(
    url: str, width: Optional[Any] = None, height: Optional[Any] = None
) -> bool:
    """Filter candidate product image URLs for HTTPS, non-icon paths, and reasonable dimensions."""
    if not url or isinstance(url, str) is False:
        return False
    u = url.strip()
    if not u.startswith("https://"):
        return False
    lower = u.lower()
    if any(tok in lower for tok in _SKIP_URL_TOKENS):
        return False
    host = urlparse(lower).netloc.removeprefix("www.")
    if any(host == d or host.endswith(f".{d}") for d in _BLOCKED_IMAGE_DOMAINS):
        return False
    try:
        w = int(width) if width is not None and str(width).isdigit() else None
        h = int(height) if height is not None and str(height).isdigit() else None
    except (TypeError, ValueError):
        w = h = None
    if (w is not None and w < 200) or (h is not None and h < 200):
        return False
    return True


def _extract_relevance_tokens(item_name: str, search_queries: Optional[List[str]] = None) -> List[str]:
    """Extract distinctive brand, model, and product tokens for relevance scoring."""
    raw = f"{item_name or ''} {(search_queries or [''])[0]}"
    tokens: List[str] = []
    seen: set[str] = set()
    for tok in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", raw.lower()):
        if tok in seen:
            continue
        is_part_like = "-" in tok or any(ch.isdigit() for ch in tok)
        if not is_part_like and (len(tok) < 3 or tok in _IMAGE_STOPWORDS):
            continue
        seen.add(tok)
        tokens.append(tok)
        if "-" in tok:
            for sub in tok.split("-"):
                if len(sub) >= 3 and sub not in seen and sub not in _IMAGE_STOPWORDS:
                    seen.add(sub)
                    tokens.append(sub)
    return tokens


def score_image_candidate(
    item_name: str,
    img_url: str,
    title: str = "",
    page_url: str = "",
    search_queries: Optional[List[str]] = None,
) -> int:
    """Score how relevant an image search result is to the watched product."""
    tokens = _extract_relevance_tokens(item_name, search_queries)
    if not tokens:
        return 1
    hay = f"{title} {page_url} {img_url}".lower()
    score = 0
    matched = 0
    brand_tok = tokens[0]
    for tok in tokens:
        if tok in hay:
            matched += 1
            if "-" in tok or any(ch.isdigit() for ch in tok):
                score += 4
            elif tok == brand_tok:
                score += 3
            else:
                score += 2
    min_required = 2 if len(tokens) >= 4 else 1
    if matched < min_required:
        return 0
    # Extra boost when candidate comes from brand domain (e.g. malwoodusa.com, dewitts.com)
    page_host = urlparse(page_url or "").netloc.lower()
    if len(brand_tok) >= 4 and brand_tok in page_host:
        score += 3
    return score


async def _searxng_images(query: str, searxng_url: str, max_results: int = 20) -> List[dict[str, str]]:
    """Query self-hosted SearXNG image search JSON endpoint."""
    endpoint = f"{searxng_url.rstrip('/')}/search"
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            endpoint,
            params={"q": query, "categories": "images", "format": "json", "language": "en-US"},
            headers={"Accept": "application/json", "User-Agent": _USER_AGENT},
        )
        resp.raise_for_status()
        data = resp.json()
    rows: List[dict[str, str]] = []
    for row in data.get("results", []):
        img_url = (row.get("img_src") or row.get("image") or "").strip()
        if not is_valid_candidate_url(img_url):
            continue
        rows.append(
            {
                "img_url": img_url,
                "title": str(row.get("title") or ""),
                "page_url": str(row.get("url") or ""),
            }
        )
        if len(rows) >= max_results:
            break
    return rows


def _ddgs_images_sync(query: str, max_results: int = 12) -> List[dict[str, str]]:
    from ddgs import DDGS

    rows: List[dict[str, str]] = []
    with DDGS() as ddgs:
        for row in ddgs.images(query, max_results=max_results):
            img_url = (row.get("image") or "").strip()
            if is_valid_candidate_url(img_url, row.get("width"), row.get("height")):
                rows.append(
                    {
                        "img_url": img_url,
                        "title": str(row.get("title") or ""),
                        "page_url": str(row.get("url") or ""),
                    }
                )
    return rows


async def fetch_product_image(
    item_name: str,
    search_queries: Optional[List[str]] = None,
    retail_urls: Optional[List[str]] = None,
    preferred_url: Optional[str] = None,
    exclude_urls: Optional[List[str]] = None,
    searxng_url: str = "",
) -> dict[str, Any]:
    """Discover, verify, download, and cache a relevant representative product image (<= 1 MB)."""
    candidates: List[str] = []
    excluded = {u.strip() for u in (exclude_urls or []) if u and u.strip()}
    seen: set[str] = set(excluded)

    def _add(url: Optional[str]) -> None:
        if url and url.startswith("https://") and url not in seen and is_valid_candidate_url(url):
            seen.add(url)
            candidates.append(url)

    if preferred_url and is_valid_candidate_url(preferred_url):
        _add(preferred_url.strip())

    # Verified product-page images (JSON-LD / og:image from retail scans) take top priority.
    for u in retail_urls or []:
        _add(u)

    # Clean item name (stripping parenthetical notes), then primary search query.
    clean_name = re.sub(r"\([^)]*\)", " ", item_name or "").strip()
    clean_name = re.sub(r"\s+", " ", clean_name)
    image_queries: List[str] = []
    if clean_name:
        image_queries.append(clean_name[:80])
    if search_queries:
        first_q = str(search_queries[0]).strip()
        if first_q and first_q.lower() != clean_name.lower():
            image_queries.append(first_q[:80])

    if not preferred_url:
        scored_hits: List[tuple[int, str]] = []
        effective_searxng = searxng_url.strip()
        if not effective_searxng:
            try:
                from argos.config import get_settings

                effective_searxng = (get_settings().searxng_url or "").strip()
            except Exception:
                effective_searxng = ""

        for q in image_queries[:2]:
            raw_rows: List[dict[str, str]] = []
            if effective_searxng:
                try:
                    raw_rows = await _searxng_images(q, effective_searxng, max_results=20)
                except Exception as exc:
                    logger.debug("SearXNG image search failed for %r: %s", q, exc)
            if not raw_rows:
                try:
                    raw_rows = await asyncio.to_thread(_ddgs_images_sync, q, 14)
                except Exception as exc:
                    logger.debug("DDGS image search failed for %r: %s", q, exc)

            for r in raw_rows:
                sc = score_image_candidate(
                    item_name,
                    r["img_url"],
                    title=r.get("title", ""),
                    page_url=r.get("page_url", ""),
                    search_queries=search_queries,
                )
                if sc > 0:
                    scored_hits.append((sc, r["img_url"]))
            if len(scored_hits) >= 6:
                break

        scored_hits.sort(key=lambda pair: pair[0], reverse=True)
        for _, u in scored_hits:
            _add(u)

    if not candidates:
        return {"image_url": "", "image_data": None, "image_mime": ""}

    oversized_fallback_url = ""
    async with httpx.AsyncClient(
        timeout=10.0,
        follow_redirects=True,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "image/avif,image/webp,image/png,image/jpeg,*/*;q=0.8",
        },
    ) as client:
        for url in candidates[:10]:
            try:
                resp = await client.get(url)
                if resp.status_code != 200:
                    continue
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                if ctype not in _ALLOWED_IMAGE_MIMES:
                    ext_path = urlparse(url).path.lower()
                    if ctype == "application/octet-stream" and ext_path.endswith(
                        (".jpg", ".jpeg", ".png", ".webp", ".avif")
                    ):
                        ctype = (
                            "image/jpeg"
                            if ext_path.endswith((".jpg", ".jpeg"))
                            else f"image/{ext_path.rsplit('.', 1)[-1]}"
                        )
                    else:
                        continue
                data = resp.content
                if len(data) < 2048 or not _looks_like_real_image(data):
                    continue
                if len(data) <= 1_000_000:
                    return {
                        "image_url": url,
                        "image_data": data,
                        "image_mime": "image/jpeg" if ctype == "image/jpg" else ctype,
                    }
                if not oversized_fallback_url:
                    oversized_fallback_url = url
            except Exception as exc:
                logger.debug("Product image download failed for %s: %s", url, exc)
                continue

    if oversized_fallback_url:
        return {"image_url": oversized_fallback_url, "image_data": None, "image_mime": ""}
    return {"image_url": "", "image_data": None, "image_mime": ""}


def fallback_svg_for_category(category: str, name: str) -> bytes:
    """Return a clean inline-safe SVG emblem when no product photo is stored."""
    cat = (category or "general").strip().lower()
    palette = {
        "automotive": ("#0f172a", "#38bdf8", "AUTO"),
        "automotive_performance": ("#0f172a", "#38bdf8", "AUTO"),
        "automotive_oem": ("#0f172a", "#38bdf8", "AUTO"),
        "tools": ("#1c1917", "#f59e0b", "TOOL"),
        "electronics": ("#090d16", "#818cf8", "TECH"),
        "outdoor": ("#052e16", "#34d399", "GEAR"),
        "outdoor_camping": ("#052e16", "#34d399", "GEAR"),
        "home": ("#1e1b4b", "#f472b6", "HOME"),
        "home_improvement": ("#1e1b4b", "#f472b6", "HOME"),
        "kitchen": ("#1e1b4b", "#f472b6", "HOME"),
    }
    bg, accent, badge = palette.get(cat, ("#0f172a", "#38bdf8", "ITEM"))
    short_title = html.escape((name or "Argos Watch").strip()[:28])
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="480" height="320" viewBox="0 0 480 320">'
        f'<rect width="480" height="320" rx="16" fill="{bg}"/>'
        f'<circle cx="240" cy="132" r="52" fill="none" stroke="{accent}" stroke-width="4" opacity="0.85"/>'
        f'<text x="240" y="140" text-anchor="middle" font-family="system-ui,sans-serif" '
        f'font-size="20" font-weight="700" fill="{accent}">{badge}</text>'
        f'<text x="240" y="232" text-anchor="middle" font-family="system-ui,sans-serif" '
        f'font-size="18" font-weight="600" fill="#e2e8f0">{short_title}</text>'
        f'</svg>'
    )
    return svg.encode("utf-8")

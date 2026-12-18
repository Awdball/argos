"""Shared browser concurrency guard, Patchright stealth launcher, and curl_cffi helpers."""

import asyncio
from contextlib import asynccontextmanager
import importlib.util
import logging
import shutil
from typing import Any, AsyncIterator, Optional

logger = logging.getLogger(__name__)
BROWSER_LOCK = asyncio.Lock()


def is_browser_available() -> bool:
    """Return True if patchright or playwright is installed."""
    return (
        importlib.util.find_spec("patchright") is not None
        or importlib.util.find_spec("playwright") is not None
    )


def get_async_playwright() -> tuple[Any, bool]:
    """Return (async_playwright, using_patchright), preferring Patchright."""
    if importlib.util.find_spec("patchright") is not None:
        from patchright.async_api import async_playwright

        return async_playwright, True
    from playwright.async_api import async_playwright

    return async_playwright, False


async def launch_stealth_chromium(p: Any) -> Any:
    """Launch headless Chromium using the system Debian binary if present."""
    exe_path = shutil.which("chromium") or shutil.which("chromium-browser") or None
    return await p.chromium.launch(
        executable_path=exe_path,
        headless=True,
        args=[
            "--disable-blink-features=AutomationControlled",
            "--no-sandbox",
            "--disable-dev-shm-usage",
        ],
    )


@asynccontextmanager
async def stealth_browser_session(
    p: Any, cdp_url: str = ""
) -> AsyncIterator[tuple[Any, bool]]:
    """Yield (browser, is_remote_cdp), preferring chromium-webtop CDP when configured."""
    target_cdp = (cdp_url or "").strip()
    if target_cdp:
        try:
            browser = await p.chromium.connect_over_cdp(target_cdp, timeout=8000)
            yield browser, True
            return
        except Exception as exc:
            logger.warning("Remote CDP %s unavailable (%s); falling back to local Chromium", target_cdp, exc)

    browser = await launch_stealth_chromium(p)
    try:
        yield browser, False
    finally:
        try:
            await asyncio.wait_for(browser.close(), timeout=10.0)
        except Exception as exc:
            logger.debug("Browser close timed out or failed: %s", exc)


async def fetch_html_curl_cffi(url: str, timeout: float = 12.0) -> Optional[tuple[int, str]]:
    """Fetch a URL using Chrome TLS/HTTP2 impersonation via curl_cffi if available."""
    if importlib.util.find_spec("curl_cffi") is None:
        return None
    from curl_cffi.requests import AsyncSession

    async with AsyncSession(impersonate="chrome", timeout=timeout) as session:
        resp = await session.get(url, allow_redirects=True)
        return resp.status_code, resp.text


_BROWSER_PACING_KEY = "browser_domain_pacing"
_DEFAULT_MIN_GAP_SECONDS = 45.0


def _load_pacing_map() -> dict:
    import json
    from argos.db import get_session
    from argos.models import AppSetting

    try:
        with get_session() as session:
            row = session.get(AppSetting, _BROWSER_PACING_KEY)
            if row and row.value:
                data = json.loads(row.value)
                return data if isinstance(data, dict) else {}
    except Exception:
        return {}
    return {}


def _save_pacing_map(data: dict) -> None:
    import json
    from argos.db import get_session
    from argos.models import AppSetting

    try:
        with get_session() as session:
            row = session.get(AppSetting, _BROWSER_PACING_KEY)
            serialized = json.dumps(data)
            if row is None:
                session.add(AppSetting(key=_BROWSER_PACING_KEY, value=serialized))
            else:
                row.value = serialized
    except Exception:
        pass


async def wait_or_check_browser_domain(domain: str, max_sleep_seconds: float = 120.0) -> Optional[str]:
    """Enforce learned per-domain pacing/cooldown. Returns error string if cooling down, else None."""
    from datetime import datetime
    from argos.models import utcnow

    dom = (domain or "").strip().lower().removeprefix("www.")
    data = _load_pacing_map()
    entry = data.get(dom) or {}
    now = utcnow()

    cd_raw = entry.get("cooldown_until")
    if cd_raw:
        try:
            cd_dt = datetime.fromisoformat(cd_raw)
            if now < cd_dt:
                mins_left = max(1, int((cd_dt - now).total_seconds() // 60))
                return f"{dom} in adaptive cooldown ({mins_left}m remaining)"
        except ValueError:
            pass

    min_gap = float(entry.get("min_gap_seconds") or _DEFAULT_MIN_GAP_SECONDS)
    last_raw = entry.get("last_request_at")
    if last_raw:
        try:
            elapsed = (now - datetime.fromisoformat(last_raw)).total_seconds()
            if elapsed < min_gap:
                wait_s = min_gap - elapsed
                if wait_s > max_sleep_seconds:
                    return f"{dom} pacing gap active ({int(wait_s)}s remaining)"
                logger.info("Adaptive pacing for %s: sleeping %.1fs (min_gap=%.1fs)", dom, wait_s, min_gap)
                await asyncio.sleep(wait_s)
        except ValueError:
            pass

    entry["last_request_at"] = utcnow().isoformat()
    entry.setdefault("min_gap_seconds", min_gap)
    data[dom] = entry
    _save_pacing_map(data)
    return None


def record_browser_domain_success(domain: str) -> float:
    """Record a clean browse; after 3 consecutive clean runs, speed up by 15% (floor 20s)."""
    dom = (domain or "").strip().lower().removeprefix("www.")
    data = _load_pacing_map()
    entry = data.get(dom) or {}
    min_gap = float(entry.get("min_gap_seconds") or _DEFAULT_MIN_GAP_SECONDS)
    ok_streak = int(entry.get("consecutive_ok") or 0) + 1
    if ok_streak >= 3:
        min_gap = max(20.0, round(min_gap * 0.85, 1))
        ok_streak = 0
    entry.update(
        {
            "min_gap_seconds": min_gap,
            "consecutive_ok": ok_streak,
            "consecutive_blocks": 0,
            "cooldown_until": None,
        }
    )
    data[dom] = entry
    _save_pacing_map(data)
    return min_gap


def record_browser_domain_challenge(domain: str) -> tuple[float, int]:
    """Record a robot/human challenge: double min_gap (cap 900s) and set exponential cooldown."""
    from datetime import timedelta
    from argos.models import utcnow

    dom = (domain or "").strip().lower().removeprefix("www.")
    data = _load_pacing_map()
    entry = data.get(dom) or {}
    min_gap = float(entry.get("min_gap_seconds") or _DEFAULT_MIN_GAP_SECONDS)
    blocks = int(entry.get("consecutive_blocks") or 0) + 1
    new_gap = min(900.0, max(60.0, round(min_gap * 2.0, 1)))
    cooldown_mins = min(240, 30 * (2 ** (blocks - 1)))
    cd_until = (utcnow() + timedelta(minutes=cooldown_mins)).isoformat()
    entry.update(
        {
            "min_gap_seconds": new_gap,
            "consecutive_ok": 0,
            "consecutive_blocks": blocks,
            "cooldown_until": cd_until,
        }
    )
    data[dom] = entry
    _save_pacing_map(data)
    logger.warning(
        "Adaptive backoff for %s: blocks=%d min_gap=%.1fs cooldown=%dm",
        dom,
        blocks,
        new_gap,
        cooldown_mins,
    )
    return new_gap, cooldown_mins

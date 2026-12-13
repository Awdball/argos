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

"""Tests for self-hosted SearXNG integration in web_search."""

import httpx
import pytest

from argos.config import Settings
from argos.providers.web_search import _searxng_search, search_web


@pytest.mark.asyncio
async def test_searxng_search_and_fallback(monkeypatch):
    def ok_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/search"
        assert request.url.params["format"] == "json"
        return httpx.Response(
            200,
            json={
                "results": [
                    {
                        "title": "McLeod RST Clutch Kit 6913-07 - Summit Racing",
                        "url": "https://www.summitracing.com/parts/mcl-6913-07",
                        "content": "$785.99 Free Shipping",
                    }
                ]
            },
        )

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.providers.web_search.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(ok_handler)}),
    )

    settings = Settings(
        database_url="sqlite:///:memory:",
        enable_telegram=False,
        searxng_url="http://searxng:8080",
    )
    hits = await search_web("McLeod 6913-07", settings, max_results=5)
    assert len(hits) == 1
    assert hits[0]["url"] == "https://www.summitracing.com/parts/mcl-6913-07"
    assert "$785.99" in hits[0]["snippet"]

    # If SearXNG errors, falls back cleanly without crashing
    def err_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    monkeypatch.setattr(
        "argos.providers.web_search.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(err_handler)}),
    )

    async def fake_exa(*args, **kwargs):
        return [{"title": "Exa Fallback", "url": "https://example.com", "snippet": "ok"}]

    monkeypatch.setattr("argos.providers.web_search._exa_mcp_search", fake_exa)
    hits_fb = await search_web("McLeod 6913-07", settings, max_results=5)
    assert hits_fb[0]["title"] == "Exa Fallback"

"""Tests for domain normalization, above-target retail ingest, Reddit fallbacks, and Parallel cooldown."""

import httpx
import pytest

from argos.companion import build_item_companion_view
from argos.config import Settings
from argos.db import get_session, init_db
from argos.models import Listing, ProviderGap, WatchItem
from argos.providers import autozone as az
from argos.providers import homedepot as hd
from argos.providers import reddit_classifieds as rc
from argos.providers import web_search as ws
from argos.scheduler import ingest_external_listing


def test_companion_preserves_w_prefixed_domains_and_ignores_resolved_gaps(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'companion_norm.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    item = WatchItem(
        id=44,
        name="NeeDoh Dream Drop",
        raw_request="NeeDoh Dream Drop",
        new_deal_target_usd=8.0,
        trusted_retailers=[
            {"name": "Walmart", "domain": "www.walmart.com", "uncommon": False},
            {"name": "Winners Circle", "domain": "winnerscircle.com", "uncommon": False},
            {"name": "Werther", "domain": "werther.com", "uncommon": False},
            {"name": "Micro Center", "domain": "microcenter.com", "uncommon": False},
        ],
    )
    resolved_gap = ProviderGap(
        domain="microcenter.com",
        retailer_name="Micro Center",
        recommended_by="universal_retail_crawl",
        status="resolved",
        reason="HTTP 403 anti-bot / access blocked",
    )
    view = build_item_companion_view(item, {"microcenter.com": resolved_gap}, settings)
    domains = {r["domain"]: r for r in view["retailer_matrix"]}

    assert "walmart.com" in domains
    assert "winnerscircle.com" in domains
    assert "werther.com" in domains
    assert "almart.com" not in domains
    assert "innerscircle.com" not in domains
    assert "erther.com" not in domains
    # Resolved gap without an active listing should not falsely render as blocked.
    assert domains["microcenter.com"]["status"] == "awaiting_scan"


@pytest.mark.asyncio
async def test_ingest_records_above_target_retail_price_without_alert(tmp_path):
    db_url = f"sqlite:///{tmp_path / 'ingest_obs.db'}"
    init_db(db_url)
    settings = Settings(database_url=db_url, enable_telegram=False)

    with get_session() as session:
        item = WatchItem(
            name="Milwaukee M18 FUEL Blower",
            raw_request="Milwaukee 3017-20",
            required_tokens=["3017-20"],
            new_deal_target_usd=179.0,
            retail_baseline_usd=199.0,
            status="active",
        )
        session.add(item)
        session.flush()
        item_id = item.id

    alerts = []

    async def fake_alert(wid, lid, reason):
        alerts.append((wid, lid, reason))

    from argos.providers.base import RawListing

    raw = RawListing(
        provider="prosupply_stealth",
        external_id="ustf-3017-20",
        url="https://www.ustoolandfastener.com/milwaukee-3017-20/",
        title="Milwaukee 3017-20 M18 FUEL Blower",
        price_usd=199.0,
        condition="new",
        market_type="retail",
    )
    res = await ingest_external_listing(raw, settings, watch_item_id=item_id, alert_cb=fake_alert)
    assert res["matched_watches"] == 0
    assert res["recorded_observations"] == 1
    assert res["alerts_sent"] == 0
    assert alerts == []

    with get_session() as session:
        saved = session.query(Listing).filter(Listing.watch_item_id == item_id).one()
        assert saved.state == "ignored"
        assert saved.landed_cost_usd == 199.0


@pytest.mark.asyncio
async def test_parallel_mcp_429_trips_cooldown(monkeypatch):
    ws._PARALLEL_COOLDOWN_UNTIL = 0.0
    calls = 0

    def handler_429(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(429, text="rate limited")

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.providers.web_search.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler_429)}),
    )

    assert await ws.parallel_mcp_search("milwaukee 3017-20") == []
    assert calls == 1
    # Subsequent call within cooldown must short-circuit without HTTP traffic.
    assert await ws.parallel_mcp_search("milwaukee 3017-20") == []
    assert calls == 1
    ws._PARALLEL_COOLDOWN_UNTIL = 0.0
    assert hd.HomedepotProvider.capabilities.normal_interval_minutes >= 120
    assert az.AutozoneProvider.capabilities.normal_interval_minutes >= 120


@pytest.mark.asyncio
async def test_reddit_classifieds_falls_back_to_pullpush_on_403(monkeypatch):
    rc._REDDIT_DIRECT_COOLDOWN_UNTIL = 0.0

    def handler(request: httpx.Request) -> httpx.Response:
        if "reddit.com/search.json" in str(request.url):
            return httpx.Response(403, text="blocked")
        if "api.pullpush.io" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "pp123",
                            "title": "[USA-TX][H] NVIDIA RTX 3060 12GB [W] $220 PayPal",
                            "selftext": "Great condition",
                            "permalink": "/r/hardwareswap/comments/pp123/rtx_3060/",
                            "subreddit": "hardwareswap",
                        }
                    ]
                },
            )
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.providers.reddit_classifieds.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    item = WatchItem(id=33, name="RTX 3060 12GB", raw_request="RTX 3060 12GB", search_queries=["RTX 3060"])
    res = await rc.RedditClassifiedsProvider().search(item, Settings(database_url="sqlite:///:memory:"))
    assert len(res.listings) == 1
    assert res.listings[0].price_usd == 220.0
    assert res.listings[0].location_text == "r/hardwareswap"
    rc._REDDIT_DIRECT_COOLDOWN_UNTIL = 0.0

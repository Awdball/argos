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
    import time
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
                            "created_utc": time.time() - 3600,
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


def test_reddit_rejects_stale_archived_sold_and_strikethrough():
    import time
    now = time.time()
    payload = {
        "data": [
            # 2017 thread (like 7j2uum): too old
            {
                "id": "old2017",
                "created_utc": 1512998801,
                "title": "[UPS] CyberPower CP1500PFCLCD - $119.99",
                "selftext": "",
                "permalink": "/r/buildapcsales/comments/7j2uum/ups/",
                "subreddit": "buildapcsales",
                "url": "https://www.bhphotovideo.com/c/product/981759-REG/cyberpower.html",
            },
            # Archived
            {
                "id": "arch1",
                "created_utc": now - 3600,
                "archived": True,
                "title": "[H] CP1500PFCLCD [W] $120",
                "selftext": "Clean",
                "permalink": "/r/hardwareswap/comments/arch1/ups/",
                "subreddit": "hardwareswap",
            },
            # Sold flair
            {
                "id": "soldflair",
                "created_utc": now - 3600,
                "link_flair_text": "Closed",
                "title": "[H] CP1500PFCLCD [W] $120",
                "selftext": "Clean",
                "permalink": "/r/hardwareswap/comments/soldflair/ups/",
                "subreddit": "hardwareswap",
            },
            # Strikethrough price only
            {
                "id": "strike1",
                "created_utc": now - 3600,
                "title": "[H] CP1500PFCLCD [W] PayPal",
                "selftext": "~~$120 shipped~~ sold to u/buyer",
                "permalink": "/r/hardwareswap/comments/strike1/ups/",
                "subreddit": "hardwareswap",
            },
            # Marked NSFW / OOS on retail deal sub
            {
                "id": "oosdeal",
                "created_utc": now - 1800,
                "over_18": True,
                "title": "[UPS] CyberPower CP1500PFCLCD - $119.99",
                "selftext": "",
                "permalink": "/r/buildapcsales/comments/oosdeal/ups/",
                "subreddit": "buildapcsales",
                "url": "https://www.bhphotovideo.com/c/product/981759-REG/cyberpower.html",
            },
            # Fresh retail deal post with external URL -> emitted as unverified retail for vendor verification
            {
                "id": "freshdeal",
                "created_utc": now - 1800,
                "title": "[UPS] CyberPower CP1500PFCLCD - $139.99",
                "selftext": "",
                "permalink": "/r/buildapcsales/comments/freshdeal/ups/",
                "subreddit": "buildapcsales",
                "is_self": False,
                "url": "https://www.bhphotovideo.com/c/product/981759-REG/cyberpower.html",
            },
        ]
    }
    parsed = rc.parse_pullpush_json(payload, now_ts=now, require_timestamp=True)
    assert len(parsed) == 1
    assert parsed[0].external_id == "freshdeal"
    assert parsed[0].market_type == "retail"
    assert parsed[0].condition == "new"
    assert parsed[0].is_verified is False
    assert parsed[0].url == "https://www.bhphotovideo.com/c/product/981759-REG/cyberpower.html"


@pytest.mark.asyncio
async def test_reddit_search_web_fallback_rejects_old_post_and_verifies_retail_link(monkeypatch):
    from argos.providers.vendor_verifier import verify_deal_at_vendor
    from argos.scoring import EvaluationResult

    rc._REDDIT_DIRECT_COOLDOWN_UNTIL = 1e12

    async def fake_search_web(query, settings, max_results=6):
        return [
            {
                "url": "https://www.reddit.com/r/buildapcsales/comments/7j2uum/ups_cyberpower_cp1500pfclcd/",
                "title": "[UPS] CyberPower CP1500PFCLCD - $119.99",
                "snippet": "CyberPower $119.99",
            }
        ]

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.pullpush.io" in url and "ids=7j2uum" in url:
            return httpx.Response(
                200,
                json={
                    "data": [
                        {
                            "id": "7j2uum",
                            "created_utc": 1512998801,
                            "title": "[UPS] CyberPower CP1500PFCLCD - $119.99",
                            "permalink": "/r/buildapcsales/comments/7j2uum/ups/",
                            "subreddit": "buildapcsales",
                            "url": "https://www.bhphotovideo.com/c/product/981759-REG/cyberpower.html",
                        }
                    ]
                },
            )
        if "api.pullpush.io" in url:
            return httpx.Response(200, json={"data": []})
        if "vendor.example.com" in url:
            return httpx.Response(404, text="404 Not Found")
        return httpx.Response(404)

    monkeypatch.setattr(rc, "search_web", fake_search_web)
    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.providers.reddit_classifieds.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    item = WatchItem(id=7, name="CyberPower CP1500PFCLCD", raw_request="CP1500PFCLCD", search_queries=["CP1500PFCLCD"])
    res = await rc.RedditClassifiedsProvider().search(
        item, Settings(database_url="sqlite:///:memory:", searxng_url="http://searxng:8080")
    )
    assert res.listings == []  # 2017 thread rejected!

    # And a retail link from reddit_classifieds MUST pass vendor_verifier before alerting
    from argos.providers.base import RawListing
    retail_raw = RawListing(
        provider="reddit_classifieds",
        external_id="rdeal1",
        url="https://vendor.example.com/cp1500pfclcd",
        title="CyberPower CP1500PFCLCD",
        price_usd=119.99,
        condition="new",
        market_type="retail",
        is_verified=False,
    )
    async with orig_client(transport=httpx.MockTransport(handler)) as c:
        ok, reason, _ev = await verify_deal_at_vendor(
            retail_raw,
            item,
            EvaluationResult(True, 119.99, 80.0, "$120"),
            Settings(database_url="sqlite:///:memory:"),
            client=c,
        )
    assert ok is False
    assert "vendor_dead_page" in reason
    rc._REDDIT_DIRECT_COOLDOWN_UNTIL = 0.0

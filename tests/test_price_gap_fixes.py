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


def test_extract_product_metadata_product_group_sku_enrichment_and_dom_fallbacks():
    from argos.providers.universal_retail import extract_product_metadata

    # 1. Schema.org ProductGroup with hasVariant offers (leaf.arcteryx.com pattern)
    pg_html = """
    <html><head><title>Atom LT Jacket Gen 2.1 Men's</title>
    <script type="application/ld+json">
    {
      "@context": "https://schema.org/",
      "@type": "ProductGroup",
      "name": "Atom LT Jacket Gen 2.1 Men's",
      "hasVariant": [{
        "@type": "Product",
        "sku": "X000006850",
        "offers": {"@type": "Offer", "price": "328", "availability": "https://schema.org/InStock"}
      }]
    }
    </script></head><body></body></html>
    """
    pg_meta = extract_product_metadata(pg_html)
    assert pg_meta is not None
    assert pg_meta["price"] == 328.0
    assert "Atom LT" in pg_meta["title"]

    # 2. Short SKU JSON-LD name enriched from <title> (electronics.sony.com pattern)
    sony_html = """
    <html><head>
    <title>Sony BRAVIA 9 II 85" Class True RGB 4K HDR Google TV | K85XR90M2 | Sony Electronics</title>
    <script type="application/ld+json">
    {"@context": "https://schema.org", "@type": "Product", "name": "K85XR90M2",
     "offers": {"@type": "Offer", "price": 6499.99}}
    </script></head><body></body></html>
    """
    sony_meta = extract_product_metadata(sony_html)
    assert sony_meta is not None
    assert sony_meta["price"] == 6499.99
    assert "Sony BRAVIA 9 II" in sony_meta["title"]

    # 3. Scoped WooCommerce DOM fallback ignoring $0.00 mini-cart in header
    woo_html = """
    <html><head><title>V8 Kit, Ford 302, Weber TB - Borla Induction</title></head><body>
    <header><span class="woocommerce-Price-amount">$ 0.00</span></header>
    <div class="summary entry-summary">
      <p class="price"><span class="woocommerce-Price-amount">&#36;&nbsp;6,520.00</span></p>
    </div></body></html>
    """
    woo_meta = extract_product_metadata(woo_html)
    assert woo_meta is not None
    assert woo_meta["price"] == 6520.0

    # 4. Holley .webprice.main-price[data-price] DOM fallback
    holley_html = """
    <html><head><title>Holley 97-436 Power Steering Pump Relocation Kit</title></head><body>
    <div class="variation-atc">
      <div class="webprice main-price" data-price="129.55" content="129.55">$129.55</div>
    </div></body></html>
    """
    holley_meta = extract_product_metadata(holley_html)
    assert holley_meta is not None
    assert holley_meta["price"] == 129.55


@pytest.mark.asyncio
async def test_universal_retail_skips_gaps_when_domain_resolves_and_handles_subdomains(monkeypatch):
    from argos.config import Settings
    from argos.models import WatchItem
    from argos.providers.universal_retail import UniversalRetailProvider

    async def fake_search_web(q, settings, max_results=6):
        if "sony" in q.lower():
            return [
                {"url": "https://electronics.sony.com/t/televisions", "title": "TVs", "snippet": ""},
                {
                    "url": "https://electronics.sony.com/tv-video/televisions/all-tvs/p/k85xr90m2",
                    "title": "Sony BRAVIA 9 II",
                    "snippet": "Flagship TV",
                },
            ]
        return [
            {
                "url": "https://leaf.arcteryx.com/us/en/shop/mens/atom-lt-hoody-gen-2-1",
                "title": "Atom LT Hoody Gen 2.1",
                "snippet": "",
            }
        ]

    monkeypatch.setattr("argos.providers.universal_retail.search_web", fake_search_web)

    async def fake_exa(urls):
        return {}

    monkeypatch.setattr("argos.providers.universal_retail.fetch_urls_exa", fake_exa)

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "/t/televisions" in u:
            return httpx.Response(200, text="<html><title>TVs</title><body>No price here</body></html>")
        if "/p/k85xr90m2" in u:
            return httpx.Response(
                200,
                text=(
                    '<html><head><title>Sony BRAVIA 9 II 85 | K85XR90M2</title>'
                    '<script type="application/ld+json">'
                    '{"@type":"Product","name":"K85XR90M2","offers":{"@type":"Offer","price":6499.99}}'
                    '</script></head><body>In stock</body></html>'
                ),
            )
        return httpx.Response(
            200,
            text=(
                '<html><head><title>Atom LT Hoody Gen 2.1</title>'
                '<script type="application/ld+json">'
                '{"@type":"ProductGroup","name":"Atom LT Hoody Gen 2.1","hasVariant":[{"@type":"Product","offers":{"@type":"Offer","price":328}}]}'
                '</script></head><body>Add to cart</body></html>'
            ),
        )

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.providers.universal_retail.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    sony_item = WatchItem(
        id=53,
        name='Sony BRAVIA 9 II 85"',
        raw_request='Sony BRAVIA 9 II 85"',
        search_queries=['Sony BRAVIA 9 II 85"'],
        trusted_retailers=[{"name": "Sony Electronics", "domain": "electronics.sony.com"}],
    )
    res_sony = await UniversalRetailProvider().search(sony_item, Settings(database_url="sqlite:///:memory:"))
    assert len(res_sony.listings) == 1
    assert res_sony.listings[0].price_usd == 6499.99
    assert res_sony.gaps == []

    arc_item = WatchItem(
        id=41,
        name="Arc'teryx Pro Atom LT Hoody Gen 2.1",
        raw_request="Arc'teryx Atom LT",
        search_queries=["Arc'teryx Atom Gen 2.1"],
        trusted_retailers=[{"name": "Arc'teryx", "domain": "arcteryx.com"}],
    )
    res_arc = await UniversalRetailProvider().search(arc_item, Settings(database_url="sqlite:///:memory:"))
    assert len(res_arc.listings) == 1
    assert res_arc.listings[0].location_text == "Arc'teryx"
    assert res_arc.gaps == []


def test_scoring_allows_looking_for_in_retail_and_companion_rolls_up_subdomains():
    from argos.companion import build_item_companion_view
    from argos.config import Settings
    from argos.models import Listing, PriceBenchmark, WatchItem
    from argos.providers.base import RawListing
    from argos.scoring import evaluate_listing

    item = WatchItem(
        id=49,
        name="FR Skates SL Seven",
        raw_request="FR Skates SL Seven",
        required_tokens=["fr", "sl seven"],
        new_deal_target_usd=380.0,
        retail_baseline_usd=450.0,
        trusted_retailers=[{"name": "Arc'teryx", "domain": "arcteryx.com"}],
    )
    retail_raw = RawListing(
        provider="universal_retail",
        external_id="fr1",
        url="https://frskates.com/en/inline-skates/135-fr-sl-seven.html",
        title="FR - SL SEVEN - GREY & BLUE",
        description="Designed for skaters looking for freestyle precision.",
        price_usd=300.0,
        condition="new",
        market_type="retail",
    )
    ev_retail = evaluate_listing(retail_raw, item, Settings(database_url="sqlite:///:memory:"))
    assert ev_retail.passed is True

    wtb_raw = RawListing(
        provider="craigslist",
        external_id="cl1",
        url="https://chicago.craigslist.org/skates/1",
        title="Looking for FR SL Seven skates",
        price_usd=200.0,
        condition="used",
        market_type="secondhand",
    )
    ev_wtb = evaluate_listing(wtb_raw, item, Settings(database_url="sqlite:///:memory:"))
    assert ev_wtb.passed is False
    assert ev_wtb.reason == "universal_negative:looking for"

    arc_item = WatchItem(
        id=41,
        name="Arc'teryx Pro Atom LT Hoody Gen 2.1",
        raw_request="Arc'teryx Atom",
        new_deal_target_usd=270.0,
        retail_baseline_usd=300.0,
        trusted_retailers=[{"name": "Arc'teryx", "domain": "arcteryx.com"}],
    )
    arc_item.listings = [
        Listing(
            id=1,
            watch_item_id=41,
            provider="universal_retail",
            external_id="a1",
            url="https://leaf.arcteryx.com/us/en/shop/mens/atom-lt-jacket-gen-2-1",
            title="Atom LT Gen 2.1",
            price_usd=328.0,
            shipping_usd=0.0,
            landed_cost_usd=328.0,
            condition="new",
            deal_reason="above_target",
            state="ignored",
        )
    ]
    arc_item.benchmarks = [
        PriceBenchmark(
            id=1,
            watch_item_id=41,
            source="msrp_induction",
            market_type="new",
            price_usd=300.0,
            url="https://arcteryx.com/us/en/shop/mens/atom",
            title="Atom",
        )
    ]
    view = build_item_companion_view(arc_item, {}, Settings(database_url="sqlite:///:memory:"))
    arc_rows = [r for r in view["retailer_matrix"] if "arcteryx" in r["domain"]]
    assert len(arc_rows) == 1
    assert arc_rows[0]["domain"] == "arcteryx.com"
    assert arc_rows[0]["status"] == "live_price"
    assert arc_rows[0]["price_usd"] == 328.0


def test_stock_page_active_add_to_cart_beats_disclaimer_discontinued():
    from argos.providers.stock_page import parse_stock_page

    html = """
    <html><body><main>
      <h1>Sony BRAVIA 9 II 85"</h1>
      <button type="button">ADD TO CART</button>
      <p class="legal">Third-party services may be changed, interrupted, or discontinued at any time.</p>
    </main></body></html>
    """
    st = parse_stock_page(html, "https://electronics.sony.com/tv-video/televisions/all-tvs/p/k85xr90m2")
    assert st.in_stock is True


@pytest.mark.asyncio
async def test_ebay_shipping_context_cheapest_option_detail_fallback_and_north_america_filter(monkeypatch):
    from argos.config import Settings
    from argos.models import WatchItem
    from argos.providers.ebay import EbayProvider

    captured_requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if "/identity/v1/oauth2/token" in u:
            return httpx.Response(200, json={"access_token": "tok123", "expires_in": 7200})
        if "/buy/browse/v1/item_summary/search" in u:
            captured_requests.append({
                "filter": request.url.params.get("filter"),
                "enduserctx": request.headers.get("X-EBAY-C-ENDUSERCTX"),
            })
            return httpx.Response(
                200,
                json={
                    "itemSummaries": [
                        {
                            "itemId": "v1|111|0",
                            "title": "Widget US Cheapest Ship",
                            "price": {"value": "140.00"},
                            "shippingOptions": [
                                {"shippingCost": {"value": "85.00"}},
                                {"shippingCost": {"value": "40.00"}},
                            ],
                            "itemLocation": {"city": "Dallas", "stateOrProvince": "TX", "country": "US"},
                            "condition": "Used",
                            "itemWebUrl": "https://www.ebay.com/itm/111",
                        },
                        {
                            "itemId": "v1|222|0",
                            "title": "Widget CA Unquoted Search Shipping",
                            "price": {"value": "150.00"},
                            "itemLocation": {"city": "Toronto", "stateOrProvince": "ON", "country": "CA"},
                            "condition": "Used",
                            "itemWebUrl": "https://www.ebay.com/itm/222",
                        },
                        {
                            "itemId": "v1|333|0",
                            "title": "Widget CN Overseas",
                            "price": {"value": "110.00"},
                            "shippingOptions": [{"shippingCost": {"value": "15.00"}}],
                            "itemLocation": {"city": "Shenzhen", "country": "CN"},
                            "condition": "Used",
                            "itemWebUrl": "https://www.ebay.com/itm/333",
                        },
                    ]
                },
            )
        if "/buy/browse/v1/item/v1%7C222%7C0" in u:
            return httpx.Response(
                200,
                json={
                    "itemId": "v1|222|0",
                    "shippingOptions": [{"shippingCost": {"value": "35.00"}}],
                },
            )
        return httpx.Response(404)

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.providers.ebay.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    cfg = Settings(
        database_url="sqlite:///:memory:",
        ebay_client_id="ReedFieg-argos-PRD-abc",
        ebay_client_secret="sec123",
        home_postal="76227",
    )
    item_na = WatchItem(
        id=90,
        name="Widget",
        raw_request="Widget",
        search_queries=["Widget"],
        used_deal_target_usd=200.0,
        north_america_only=True,
    )
    res_na = await EbayProvider().search(item_na, cfg)
    assert len(captured_requests) == 1
    assert "itemLocationRegion:NORTH_AMERICA" in (captured_requests[0]["filter"] or "")
    assert "zip%3D76227" in (captured_requests[0]["enduserctx"] or "")
    by_id = {x.external_id: x for x in res_na.listings}
    assert set(by_id.keys()) == {"v1|111|0", "v1|222|0"}
    assert by_id["v1|111|0"].shipping_usd == 40.0
    assert by_id["v1|222|0"].shipping_usd == 35.0
    assert by_id["v1|222|0"].shipping_known is True

    # Worldwide enabled: filter omitted and CN listing included
    item_ww = WatchItem(
        id=91,
        name="Widget",
        raw_request="Widget",
        search_queries=["Widget"],
        used_deal_target_usd=200.0,
        north_america_only=False,
    )
    res_ww = await EbayProvider().search(item_ww, cfg)
    assert "itemLocationRegion" not in (captured_requests[1]["filter"] or "")
    assert "v1|333|0" in {x.external_id for x in res_ww.listings}


def test_scoring_shipping_unknown_and_landed_breakdown():
    from argos.config import Settings
    from argos.models import WatchItem
    from argos.providers.base import RawListing
    from argos.scoring import evaluate_listing

    cfg = Settings(database_url="sqlite:///:memory:")
    item = WatchItem(
        id=92,
        name="Widget",
        raw_request="Widget",
        required_tokens=["widget"],
        used_deal_target_usd=200.0,
    )

    # Unquoted shipping must NOT be treated as $0 free shipping
    unknown_ship = RawListing(
        provider="ebay",
        external_id="u1",
        url="https://www.ebay.com/itm/1",
        title="Used Widget",
        price_usd=120.0,
        shipping_usd=0.0,
        shipping_known=False,
        condition="used",
        market_type="secondhand",
    )
    ev_unk = evaluate_listing(unknown_ship, item, cfg)
    assert ev_unk.passed is False
    assert ev_unk.reason == "shipping_unknown"

    # High shipping pushes landed cost over target
    high_ship = RawListing(
        provider="ebay",
        external_id="u2",
        url="https://www.ebay.com/itm/2",
        title="Used Widget",
        price_usd=150.0,
        shipping_usd=100.0,
        shipping_known=True,
        condition="used",
        market_type="secondhand",
    )
    ev_high = evaluate_listing(high_ship, item, cfg)
    assert ev_high.passed is False
    assert "above_target:$250.00>$200.00" in ev_high.reason

    # Passing deal includes explicit item + shipping breakdown
    ok_ship = RawListing(
        provider="ebay",
        external_id="u3",
        url="https://www.ebay.com/itm/3",
        title="Used Widget",
        price_usd=140.0,
        shipping_usd=40.0,
        shipping_known=True,
        condition="used",
        market_type="secondhand",
    )
    ev_ok = evaluate_listing(ok_ship, item, cfg)
    assert ev_ok.passed is True
    assert ev_ok.landed_cost_usd == 180.0
    assert "$140.00 + $40.00 ship" in ev_ok.reason


@pytest.mark.asyncio
async def test_ai_endpoints_config_routing_feature_auth_and_admin_api(monkeypatch):
    from fastapi.testclient import TestClient

    from argos.api import create_app
    from argos.config import Settings
    from argos.db import get_session, init_db
    from argos.ollama_client import chat_json

    cfg = Settings(
        database_url="sqlite:///:memory:",
        argos_api_key="test-admin-key",
        argos_require_auth=False,
        enable_scheduler=False,
    )
    init_db(cfg.database_url)

    seen_calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_calls.append({
            "url": str(request.url),
            "auth": request.headers.get("Authorization"),
            "body": request.content.decode("utf-8"),
        })
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"ok": true}'}}]},
        )

    orig_client = httpx.AsyncClient
    monkeypatch.setattr(
        "argos.ollama_client.httpx.AsyncClient",
        lambda *a, **kw: orig_client(*a, **{**kw, "transport": httpx.MockTransport(handler)}),
    )

    app = create_app(cfg)
    with TestClient(app) as client:
        # 1. Default GET returns env local-ollama preset
        r0 = client.get("/api/admin/ai-endpoints", headers={"X-Api-Key": "test-admin-key"})
        assert r0.status_code == 200
        d0 = r0.json()
        assert d0["active_endpoint_id"] == "local-ollama"
        assert len(d0["presets"]) >= 4

        # 2. Save Google Gemini OpenAI-compat endpoint with induction=True, deal_vetting=False
        r1 = client.put(
            "/api/admin/ai-endpoints",
            headers={"X-Api-Key": "test-admin-key"},
            json={
                "active_endpoint_id": "ep-gemini",
                "endpoints": [
                    {
                        "id": "local-ollama",
                        "name": "Local Ollama",
                        "base_url": "http://ollama:11434",
                        "model": "qwen3.8:27b",
                        "api_format": "ollama",
                        "authorized_features": {"induction": True, "deal_vetting": True},
                    },
                    {
                        "id": "ep-gemini",
                        "name": "Google Gemini",
                        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                        "model": "gemini-2.5-flash",
                        "api_key": "AIza-secret-test-key",
                        "api_format": "openai",
                        "authorized_features": {"induction": True, "deal_vetting": False},
                    },
                ],
            },
        )
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["active_endpoint_id"] == "ep-gemini"
        gem = next(e for e in d1["endpoints"] if e["id"] == "ep-gemini")
        assert gem["has_api_key"] is True
        assert "api_key" not in gem

        # 3. Updating again without api_key preserves saved secret
        r2 = client.put(
            "/api/admin/ai-endpoints",
            headers={"X-Api-Key": "test-admin-key"},
            json={
                "active_endpoint_id": "ep-gemini",
                "endpoints": [
                    {
                        "id": "ep-gemini",
                        "name": "Google Gemini Pro",
                        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                        "model": "gemini-2.5-pro",
                        "api_format": "openai",
                        "authorized_features": {"induction": True, "deal_vetting": False},
                    }
                ],
            },
        )
        assert r2.status_code == 200
        assert r2.json()["endpoints"][0]["has_api_key"] is True

        # 4. Test Connection endpoint uses saved key + OpenAI /chat/completions
        r_test = client.post(
            "/api/admin/ai-endpoints/test",
            headers={"X-Api-Key": "test-admin-key"},
            json={
                "id": "ep-gemini",
                "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                "model": "gemini-2.5-pro",
                "api_format": "openai",
            },
        )
        assert r_test.status_code == 200
        assert r_test.json()["ok"] is True
        assert seen_calls[-1]["url"] == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"
        assert seen_calls[-1]["auth"] == "Bearer AIza-secret-test-key"

        # 6. Saving as a new named preset clones the saved API key cleanly
        r_clone = client.put(
            "/api/admin/ai-endpoints",
            headers={"X-Api-Key": "test-admin-key"},
            json={
                "active_endpoint_id": "ep-gemini",
                "endpoints": [
                    {
                        "id": "ep-gemini",
                        "name": "Google Gemini Pro",
                        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                        "model": "gemini-2.5-pro",
                        "api_format": "openai",
                        "authorized_features": {"induction": True, "deal_vetting": False},
                    },
                    {
                        "id": "ep-gemini-flash",
                        "name": "Google Gemini Flash",
                        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
                        "model": "gemini-2.5-flash",
                        "api_format": "openai",
                        "clone_key_from_id": "ep-gemini",
                        "authorized_features": {"induction": True, "deal_vetting": True},
                    },
                ],
            },
        )
        assert r_clone.status_code == 200
        cloned = next(e for e in r_clone.json()["endpoints"] if e["id"] == "ep-gemini-flash")
        assert cloned["has_api_key"] is True

    # 5. Runtime chat_json routes authorized feature ("induction") and skips unauthorized ("deal_vetting")
    before = len(seen_calls)
    res_ind = await chat_json("sys", "user", cfg, feature="induction")
    assert res_ind == {"ok": True}
    assert len(seen_calls) == before + 1

    res_vet = await chat_json("sys", "user", cfg, feature="deal_vetting")
    assert res_vet is None
    assert len(seen_calls) == before + 1  # zero network calls when deal_vetting unchecked!


@pytest.mark.asyncio
async def test_named_availability_hunt_induction_and_scoring(tmp_path, monkeypatch):
    """Named in_stock watches search all retail/marketplace providers and respect optional max_price_usd cap."""
    from fastapi.testclient import TestClient

    from argos.config import Settings
    from argos.db import get_session, init_db
    from argos.main import create_app
    from argos.models import WatchItem
    from argos.providers.base import RawListing
    from argos.providers.stock_page import StockPageStatus
    from argos.scoring import evaluate_listing

    db_url = f"sqlite:///{tmp_path / 'availability_hunt.db'}"
    init_db(db_url)
    cfg = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    async def fake_chat_json(*args, **kwargs):
        return None

    async def fake_search_web(*args, **kwargs):
        return []

    async def fake_stock_page(url: str, cfg_arg: Settings):
        return (
            StockPageStatus(
                in_stock=False,
                reason="Out of stock",
                title="NeeDoh Dream Drop",
                price_usd=12.99,
                image_url="",
            ),
            None,
        )

    monkeypatch.setattr("argos.inductor.chat_json", fake_chat_json)
    monkeypatch.setattr("argos.inductor.search_web", fake_search_web)
    monkeypatch.setattr("argos.inductor.fetch_stock_page", fake_stock_page)

    client = TestClient(create_app(cfg, enable_background=False))

    # 1. Uncapped named Availability Hunt with optional watch_url
    r_uncapped = client.post(
        "/api/items/induct",
        json={
            "raw_request": "NeeDoh Dream Drop",
            "watch_mode": "in_stock",
            "watch_url": "https://www.schylling.com/p/needoh-dream-drop",
            "auto_activate": True,
            "notify_telegram": False,
            "fetch_image": False,
        },
    )
    assert r_uncapped.status_code == 200
    d1 = r_uncapped.json()
    assert d1["watch_mode"] == "in_stock"
    assert d1["new_deal_target_usd"] is None
    assert "stock_page" in d1["active_providers"]
    assert "universal_retail" in d1["active_providers"]
    assert "ebay" in d1["active_providers"]

    # 2. Capped named Availability Hunt (anti-scalper Max Price Cap)
    r_capped = client.post(
        "/api/items/induct",
        json={
            "raw_request": "NeeDoh Dream Drop Limited",
            "watch_mode": "in_stock",
            "max_price_usd": 20.0,
            "auto_activate": True,
            "notify_telegram": False,
            "fetch_image": False,
        },
    )
    assert r_capped.status_code == 200
    d2 = r_capped.json()
    assert d2["watch_mode"] == "in_stock"
    assert d2["new_deal_target_usd"] == 20.0
    assert "universal_retail" in d2["active_providers"]
    assert "ebay" in d2["active_providers"]

    # 3. Scoring: verified hit passes at any price when uncapped
    with get_session() as s:
        item_uncapped = s.get(WatchItem, d1["id"])
        item_capped = s.get(WatchItem, d2["id"])
        assert item_uncapped is not None and item_capped is not None

        verified_hit = RawListing(
            provider="universal_retail",
            external_id="retail-1",
            title="Schylling NeeDoh Dream Drop",
            url="https://example.com/needoh",
            price_usd=45.0,
            condition="new",
            is_verified=True,
        )
        ev_uncapped = evaluate_listing(verified_hit, item_uncapped, cfg)
        assert ev_uncapped.passed is True
        assert ev_uncapped.reason.startswith("IN STOCK")

        # 4. Scoring: anti-scalper cap rejects overpriced hit, passes within cap
        ev_over_cap = evaluate_listing(verified_hit, item_capped, cfg)
        assert ev_over_cap.passed is False
        assert ev_over_cap.reason.startswith("above_target:")

        within_cap_hit = RawListing(
            provider="universal_retail",
            external_id="retail-2",
            title="Schylling NeeDoh Dream Drop Limited",
            url="https://example.com/needoh-retail",
            price_usd=14.99,
            condition="new",
            is_verified=True,
        )
        ev_within_cap = evaluate_listing(within_cap_hit, item_capped, cfg)
        assert ev_within_cap.passed is True
        assert ev_within_cap.reason.startswith("IN STOCK")

        # 5. Scoring: unverified snippet-only hit is rejected in Availability Hunt
        snippet_hit = RawListing(
            provider="universal_retail",
            external_id="retail-3",
            title="Schylling NeeDoh Dream Drop",
            url="https://example.com/needoh-snippet",
            price_usd=12.99,
            condition="new",
            is_verified=False,
        )
        ev_snippet = evaluate_listing(snippet_hit, item_uncapped, cfg)
        assert ev_snippet.passed is False
        assert ev_snippet.reason == "unverified_availability_in_stock"


def test_smart_provider_selection_by_vertical():
    """Providers are filtered automatically by business vertical and policy exclusions."""
    from argos.providers.registry import select_providers_for_item

    # 1. Firearms: keep universal_retail (dealers), reddit_classifieds, stock_page (when URL set); exclude auto/home/banned marketplaces
    rifle_provs = select_providers_for_item(
        category="firearms",
        item_text="Grey Birch Manufacturing Disco Chicken .22LR 12.5",
        has_watch_url=True,
    )
    assert set(rifle_provs) == {"stock_page", "universal_retail", "reddit_classifieds"}

    # 2. Toys without watch_url: exclude automotive/home/electronics-only & stock_page
    toy_provs = select_providers_for_item(
        category="toys",
        item_text="NeeDoh Dream Drop",
        has_watch_url=False,
    )
    assert "universal_retail" in toy_provs
    assert "ebay" in toy_provs
    assert "woot" in toy_provs
    for unwanted in ("autozone", "holley_refurb", "salterracing", "homedepot", "bestbuy_browser", "stock_page"):
        assert unwanted not in toy_provs

    # 3. Automotive parts: include automotive specialty providers, exclude bestbuy_browser
    auto_provs = select_providers_for_item(
        category="automotive",
        item_text="Holley 20-370 Small Block Ford Accessory Drive",
        has_watch_url=False,
    )
    assert "holley_refurb" in auto_provs
    assert "salterracing" in auto_provs
    assert "autozone" in auto_provs
    assert "universal_retail" in auto_provs
    assert "bestbuy_browser" not in auto_provs
    assert "stock_page" not in auto_provs


def test_accessory_part_and_price_floor_filters_reject_blower_junk():
    """Accessories, replacement parts, manuals, and sub-18% prices are rejected while blower+battery kits pass."""
    from argos.config import Settings
    from argos.inductor import _enforce_request_variant_guards
    from argos.models import WatchItem
    from argos.providers.base import RawListing
    from argos.scoring import evaluate_listing

    cfg = Settings(enable_telegram=False, enable_scheduler=False)
    plan = {
        "required_tokens": ["m18", "fuel", "blower"],
        "negative_keywords": ["battery", "charger", "kit", "nozzle", "m12"],
    }
    _enforce_request_variant_guards("milwaukee fuel M18 blower", "Milwaukee M18 FUEL Blower", plan)
    assert "battery" not in plan["negative_keywords"]
    assert "charger" not in plan["negative_keywords"]
    assert "kit" not in plan["negative_keywords"]

    item = WatchItem(
        name="Milwaukee M18 FUEL Blower",
        raw_request="milwaukee fuel M18 blower",
        watch_mode="deal",
        retail_baseline_usd=199.0,
        new_deal_target_usd=179.0,
        used_deal_target_usd=120.0,
        required_tokens=plan["required_tokens"],
        negative_keywords=plan["negative_keywords"],
    )

    bad_cases = [
        ("Leaf Blower Wall Mount for Milwaukee M18 Fuel - Compatible with 3017-20", 25.99),
        ("Milwaukee SWITCH & BOARD FOR 3017-20 M18 Fuel Blower", 64.99),
        ("Milwaukee HOUSING SET FOR 3017-20 M18 Fuel Blower", 59.99),
        ("Milwaukee M18 Fuel Blower Operator's Manual #3017-20", 6.99),
        ("Milwaukee INLET VENT FOR 3017-20 M18 Fuel Blower", 19.99),
    ]
    for idx, (title, price) in enumerate(bad_cases):
        res = evaluate_listing(
            RawListing(
                provider="ebay",
                external_id=f"bad-{idx}",
                url=f"https://www.ebay.com/itm/{idx}",
                title=title,
                price_usd=price,
                condition="new",
                market_type="secondhand",
            ),
            item,
            cfg,
        )
        assert res.passed is False, f"Expected rejection for {title!r}, got passed=True ({res.reason})"

    good_kit = evaluate_listing(
        RawListing(
            provider="ebay",
            external_id="good-kit",
            url="https://www.ebay.com/itm/999",
            title="Milwaukee M18 FUEL 3017-21HD Leaf Blower Kit with 8.0Ah Battery",
            price_usd=165.0,
            condition="new",
            market_type="retail",
        ),
        item,
        cfg,
    )
    assert good_kit.passed is True


def test_ram_kit_ecc_guards_spec_scoring_and_top_n_cap(tmp_path):
    """RAM kit geometry/ECC guards, speed+CL spec bonus, and Top-N deal cap work end-to-end."""
    from datetime import datetime, timezone

    from argos.config import Settings
    from argos.db import get_session, init_db
    from argos.models import Listing, WatchItem
    from argos.providers.base import RawListing
    from argos.scheduler import enforce_top_deals_cap
    from argos.scoring import evaluate_listing

    db_url = f"sqlite:///{tmp_path / 'ram_cap.db'}"
    init_db(db_url)
    cfg = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    ram_item = WatchItem(
        name="64GB (2x32GB) DDR4 UDIMM RAM Kit",
        raw_request="64GB (2x32GB) DDR4 Non-ECC Unbuffered UDIMM Desktop RAM",
        watch_mode="deal",
        retail_baseline_usd=380.0,
        new_deal_target_usd=350.0,
        used_deal_target_usd=320.0,
        required_tokens=["64gb", "ddr4"],
        negative_keywords=[],
        max_active_deals=2,
    )

    # 1. Reject wrong kit geometry (4x16GB, 8x8GB) and server ECC/RDIMM
    for bad_title in (
        "Corsair Vengeance RGB Pro 64 GB (4 x 16 GB) DDR4-3200",
        "SK hynix 64GB (8x8GB) DDR4 PC4-2400T 288-Pin RAM",
        "Samsung 64GB DDR4 288-Pin PC4-2666V RAM M386A8K40BM2-CTD7Y",
        "SK hynix 64GB 4DRx4 PC4-2666V DDR4 Server Memory DIMM",
    ):
        r = evaluate_listing(
            RawListing(
                provider="ebay",
                external_id=bad_title[:20],
                url="https://www.ebay.com/itm/1",
                title=bad_title,
                price_usd=240.0,
                condition="used",
                market_type="secondhand",
            ),
            ram_item,
            cfg,
        )
        assert r.passed is False, f"Expected rejection for {bad_title!r}, got passed=True"

    # 2. Faster DDR4-3600 CL16 ranks higher than slower DDR4-2400 at the exact same $300 price
    fast_ev = evaluate_listing(
        RawListing(
            provider="ebay",
            external_id="fast-3600",
            url="https://www.ebay.com/itm/10",
            title="G.SKILL Trident Z RGB 64GB (2x32GB) DDR4-3600 CL16 Desktop RAM",
            price_usd=300.0,
            condition="used",
            market_type="secondhand",
        ),
        ram_item,
        cfg,
    )
    slow_ev = evaluate_listing(
        RawListing(
            provider="ebay",
            external_id="slow-2400",
            url="https://www.ebay.com/itm/11",
            title="Corsair Vengeance LPX 64GB (2x32GB) 2400MHz DDR4 Memory RAM",
            price_usd=300.0,
            condition="used",
            market_type="secondhand",
        ),
        ram_item,
        cfg,
    )
    assert fast_ev.passed is True and slow_ev.passed is True
    assert fast_ev.deal_score > slow_ev.deal_score

    # 3. Top-N cap keeps only the top 2 highest-scoring deals and retires weaker ones
    with get_session() as s:
        s.add(ram_item)
        s.flush()
        for idx, (title, score, price) in enumerate(
            [
                ("Best DDR4-3600", 92.0, 200.0),
                ("Good DDR4-3200", 78.0, 260.0),
                ("Weak DDR4-2400", 58.0, 310.0),
            ],
            start=1,
        ):
            s.add(
                Listing(
                    watch_item_id=ram_item.id,
                    provider="ebay",
                    external_id=f"ram-{idx}",
                    url=f"https://www.ebay.com/itm/{idx}",
                    title=title,
                    price_usd=price,
                    landed_cost_usd=price,
                    deal_score=score,
                    state="notified",
                )
            )
        s.flush()
        demoted = enforce_top_deals_cap(s, ram_item, datetime.now(timezone.utc))
        assert len(demoted) == 1
        rows = s.query(Listing).filter_by(watch_item_id=ram_item.id).all()
        by_title = {r.title: r.state for r in rows}
        assert by_title["Best DDR4-3600"] == "notified"
        assert by_title["Good DDR4-3200"] == "notified"
        assert by_title["Weak DDR4-2400"] == "quiesced_outcompeted"


@pytest.mark.asyncio
async def test_scheduler_provider_timeout_does_not_wedge(tmp_path, monkeypatch):
    """A hung provider search raises TimeoutError and records error without wedging scheduler."""
    import asyncio
    from argos.config import Settings
    from argos.db import get_session, init_db
    from argos.models import WatchItem
    from argos.providers.registry import get_provider
    from argos.scheduler import run_provider_for_item

    db_url = f"sqlite:///{tmp_path / 'timeout_test.db'}"
    init_db(db_url)
    cfg = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    with get_session() as s:
        it = WatchItem(
            name="Test Timeout Item",
            raw_request="Test Timeout Item",
            status="active",
            research_status="ready",
            active_providers=["craigslist"],
        )
        s.add(it)
        s.flush()
        wid = it.id

    prov = get_provider("craigslist")
    assert prov is not None

    async def hanging_search(*args, **kwargs):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(prov, "search", hanging_search)
    res = await run_provider_for_item(wid, "craigslist", cfg)
    assert res["skipped"] is False
    assert res["items_found"] == 0
    assert "timed out" in (res.get("error") or "")


@pytest.mark.asyncio
async def test_ram_capacity_mismatch_and_secondhand_dead_link_verification(monkeypatch):
    """Reject 16GB title matches on 64GB watches and verify eBay/Craigslist dead/ended links."""
    from argos.config import Settings
    from argos.models import WatchItem
    from argos.providers.base import RawListing
    from argos.providers.vendor_verifier import verify_deal_at_vendor
    from argos.scoring import evaluate_listing

    cfg = Settings(enable_telegram=False, enable_scheduler=False)
    ram_item = WatchItem(
        name="64GB (2x32GB) DDR4 UDIMM RAM Kit",
        raw_request="64GB (2x32GB) DDR4 Non-ECC Unbuffered UDIMM Desktop RAM",
        watch_mode="deal",
        retail_baseline_usd=380.0,
        new_deal_target_usd=350.0,
        used_deal_target_usd=320.0,
        required_tokens=["ddr4", "64gb|2x32gb"],
        negative_keywords=[],
    )

    # 1. Title says 16GB while description mentions 64GB -> rejected by scoring
    wrong_cap = RawListing(
        provider="ebay",
        external_id="16gb-1",
        url="https://www.ebay.com/itm/336940323321",
        title="Crucial 16GB DDR4 SDRAM PC4-2133 Memory Module",
        description="Supports 64GB total system RAM",
        price_usd=239.0,
        condition="used",
        market_type="secondhand",
    )
    ev_bad = evaluate_listing(wrong_cap, ram_item, cfg)
    assert ev_bad.passed is False
    assert ev_bad.reason == "wrong_capacity:16gb"

    alt_4x16 = RawListing(
        provider="ebay",
        external_id="alt-4x16",
        url="https://www.ebay.com/itm/336940323321",
        title="Crucial 16GB DDR4 SDRAM PC4-2133 Memory Module (CT16G4DFD8213) x 4 (Total 64GB)",
        price_usd=239.0,
        condition="used",
        market_type="secondhand",
    )
    ev_alt = evaluate_listing(alt_4x16, ram_item, cfg)
    assert ev_alt.passed is False
    assert ev_alt.reason == "wrong_kit_geometry:4x16gb"

    # 2. Craigslist deleted posting -> rejected by verify_deal_at_vendor
    cl_listing = RawListing(
        provider="craigslist",
        external_id="cl-dead",
        url="https://dallas.craigslist.org/dal/sop/d/dead/12345.html",
        title="G.Skill 64GB (2x32GB) DDR4-3600",
        price_usd=220.0,
        condition="used",
        market_type="secondhand",
    )
    ev_cl = evaluate_listing(cl_listing, ram_item, cfg)
    assert ev_cl.passed is True

    async def fake_resolve(url, client=None):
        return url

    async def fake_fetch_dead_cl(url, client=None):
        return 200, "<html><body><h2>This posting has been deleted by its author.</h2></body></html>", url

    monkeypatch.setattr("argos.providers.vendor_verifier.resolve_and_validate_url", fake_resolve)
    monkeypatch.setattr("argos.providers.vendor_verifier.fetch_vendor_page_html", fake_fetch_dead_cl)
    ok_cl, rsn_cl, ev_cl_after = await verify_deal_at_vendor(cl_listing, ram_item, ev_cl, cfg)
    assert ok_cl is False
    assert rsn_cl.startswith("vendor_dead_page:")
    assert ev_cl_after.passed is False

    # 3. eBay ended listing -> rejected by verify_deal_at_vendor
    eb_listing = RawListing(
        provider="ebay",
        external_id="eb-dead",
        url="https://www.ebay.com/itm/999999",
        title="G.Skill 64GB (2x32GB) DDR4-3600",
        price_usd=240.0,
        condition="used",
        market_type="secondhand",
    )
    ev_eb = evaluate_listing(eb_listing, ram_item, cfg)
    assert ev_eb.passed is True

    async def fake_fetch_ended_eb(url, client=None):
        return 200, "<html><body><div>This listing was ended by the seller because the item is no longer available.</div></body></html>", url

    monkeypatch.setattr("argos.providers.vendor_verifier.fetch_vendor_page_html", fake_fetch_ended_eb)
    ok_eb, rsn_eb, ev_eb_after = await verify_deal_at_vendor(eb_listing, ram_item, ev_eb, cfg)
    assert ok_eb is False
    assert rsn_eb.startswith("vendor_dead_page:")
    assert ev_eb_after.passed is False


def test_companion_excludes_rejected_price_floor_and_outcompeted_deals(tmp_path):
    """Companion view must never surface ignored price-floor junk or quiesced_outcompeted deals."""
    from argos.companion import build_item_companion_view
    from argos.config import Settings
    from argos.db import get_session, init_db
    from argos.models import Listing, WatchItem

    db_url = f"sqlite:///{tmp_path / 'comp_filter.db'}"
    init_db(db_url)
    cfg = Settings(database_url=db_url, enable_telegram=False, enable_scheduler=False)

    with get_session() as s:
        it = WatchItem(
            name="64GB (2x32GB) DDR4 UDIMM RAM Kit",
            raw_request="64GB (2x32GB) DDR4",
            retail_baseline_usd=380.0,
            used_deal_target_usd=320.0,
            status="active",
            research_status="ready",
        )
        s.add(it)
        s.flush()
        s.add_all(
            [
                Listing(
                    watch_item_id=it.id,
                    provider="facebook_browser",
                    external_id="junk-20",
                    url="https://www.facebook.com/marketplace/item/111/",
                    title="DDR4 memory (RAM) modules",
                    price_usd=20.0,
                    landed_cost_usd=20.0,
                    deal_score=0.0,
                    deal_reason="below_sane_price_floor:$20.00<$82.80",
                    state="ignored",
                ),
                Listing(
                    watch_item_id=it.id,
                    provider="ebay",
                    external_id="outcompeted-290",
                    url="https://www.ebay.com/itm/222",
                    title="Weak DDR4-2400 64GB",
                    price_usd=290.0,
                    landed_cost_usd=290.0,
                    deal_score=58.0,
                    deal_reason="$290",
                    state="quiesced_outcompeted",
                ),
                Listing(
                    watch_item_id=it.id,
                    provider="ebay",
                    external_id="real-300",
                    url="https://www.ebay.com/itm/333",
                    title="G.SKILL Trident Z 64GB (2x32GB) DDR4-3600",
                    price_usd=300.0,
                    landed_cost_usd=300.0,
                    deal_score=70.9,
                    deal_reason="$300 (6% under $320 target); DDR4-3600 (+6 spec)",
                    state="notified",
                ),
            ]
        )
        s.flush()
        s.refresh(it)
        view = build_item_companion_view(it, {}, cfg)
        titles = [d["title"] for d in view["viable_secondhand_deals"]]
        assert titles == ["G.SKILL Trident Z 64GB (2x32GB) DDR4-3600"]
        assert view["best_secondhand"]["title"] == "G.SKILL Trident Z 64GB (2x32GB) DDR4-3600"


def test_holley_non_genuine_knockoff_and_style_rejection():
    """Reject 'Holley 4150 Style' and 'For Holley' knock-offs while allowing genuine Holley carbs."""
    from argos.config import Settings
    from argos.models import WatchItem
    from argos.providers.base import RawListing
    from argos.scoring import evaluate_listing

    cfg = Settings(enable_telegram=False, enable_scheduler=False)
    holley_item = WatchItem(
        name="Holley 750 CFM 4150 4-Barrel Carburetor",
        raw_request="Holley 750 CFM 4150 4-Barrel Carburetor",
        watch_mode="deal",
        retail_baseline_usd=775.0,
        new_deal_target_usd=410.0,
        used_deal_target_usd=250.0,
        required_tokens=["holley", "4150", "750"],
        negative_keywords=[],
    )

    knockoffs = [
        ("750 CFM 4 Barrel Carburetor Holley 4150 Style Double Pumper Chevy Ford Mopar V8", 130.02, "new"),
        ("For Holley Quick Fuel 4150 Carburetor Double-Pumper 4 Barrel 750 CFM E Choke", 178.99, "new"),
        ("BR67213 Carburetor For Holley 4150 750 CFM 4 Barrel Electric Choke Aluminum Gas", 188.5, "new"),
        ("4150 BR-67213 Carb 750CFM Double-Pumper Electric Choke For Holley 4150 750 cfm", 169.9, "new"),
        ("For Holley Quick Fuel Brawler Carburetor 750 Cfm 4150 4 Barrel Electric Choke", 169.9, "new"),
        ("750 CFM Holley 4150 Style Carburetor", 295.0, "new"),
    ]
    for idx, (title, price, cond) in enumerate(knockoffs):
        ev = evaluate_listing(
            RawListing(
                provider="ebay",
                external_id=f"ko-{idx}",
                url=f"https://www.ebay.com/itm/{idx}",
                title=title,
                price_usd=price,
                condition=cond,
                market_type="secondhand",
            ),
            holley_item,
            cfg,
        )
        assert ev.passed is False, f"Expected knockoff rejection for {title!r}, got passed=True"

    # Genuine Holley carburetor for Ford 302 passes cleanly
    genuine = evaluate_listing(
        RawListing(
            provider="ebay",
            external_id="gen-1",
            url="https://www.ebay.com/itm/777777",
            title="Holley 0-80508S 750 CFM 4150 4-Barrel Carburetor for Ford 302",
            price_usd=385.0,
            condition="new",
            market_type="retail",
        ),
        holley_item,
        cfg,
    )
    assert genuine.passed is True


def test_image_fetcher_rejects_html_spoofed_as_image_mime():
    """Magic-byte guard must reject HTML error/challenge pages masquerading as image/webp."""
    from argos.image_fetcher import _looks_like_real_image

    fake_html = b'<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN"><html><body>Blocked</body></html>' * 60
    assert _looks_like_real_image(fake_html) is False
    assert _looks_like_real_image(b"\xff\xd8\xff\xe0" + b"\x00" * 3000) is True
    assert _looks_like_real_image(b"\x89PNG\r\n\x1a\n" + b"\x00" * 3000) is True
    assert _looks_like_real_image(b"RIFF\x00\x00\x00\x00WEBP" + b"\x00" * 3000) is True











